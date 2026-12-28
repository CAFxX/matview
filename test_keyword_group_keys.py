#!/usr/bin/env python3
"""A GROUP BY key named like a SQL keyword is a column, not a keyword.

Regression origin (post-merge audit of the regex-elimination change): on MySQL/MariaDB a view grouped by a column
named ``start``, ``merge``, ``truncate``, ``charset``, ``copy``, ``cache``, ``pivot`` ... was refused ("cannot
derive the comparison collation of key expression start"): the group key reaches the planner as the bare word, and
a bare word read as a statement is ``START TRANSACTION``, ``CACHE TABLE``, ``MERGE``...  On SQLite and PostgreSQL
the same words raised a raw parser error (``cache``).

The key set is every word of ``test_keyword_column_names.KEYWORDS`` (the sqlglot tokenizers and parsers of the three
dialects) plus, natively, every word the server lists. Oracle: the original view executed on the same database
(exact comparison after initial population and after DML); offline, registration must not be refused for a name.
"""

from __future__ import annotations

import itertools
import sqlite3
import unittest
import warnings
from typing import Any, List, Optional, Sequence, Tuple, cast

from matview import MaterializedViewManager, generate_materialized_view
from matview.dialects.base import DialectBaseMixin
from matview.engines import _SQL_RESERVED_KEYWORDS, Dialect, UnsupportedMaterializedViewError
from matview.reserved_words import BARE_UNSAFE_NAMES
from matview.key_collation import KeyKind, classify_mysql_key, classify_sqlite_key
from matview.logical_ir import ColumnDef
from matview.sql_frontend import (
    _is_simple_column_expr,
    _parse_select_item,
    _sqlglot_dialect,
    _quote_keywords_next_to_dots,
    _split_top_level,
    parseable_statement_text,
    _tokenize_column_def,
    parse_sql_ast,
    parse_sql_expression_fragment,
)
import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot.tokens import TokenType as SQLGlotTokenType
from test_keyword_column_names import (
    KEYWORDS,
    KNOWN_BAD,
    MysqlServerMixin,
    _FAMILY_DIALECT,
    _chunks,
    _quote,
    measured_bare_unsafe_words,
    mysql_dsn,
)


STATEMENT_WORDS = (
    "start",
    "cache",
    "merge",
    "truncate",
    "execute",
    "call",
    "charset",
    "uncache",
    "glob",
    "partitioned_by",
    "pivot",
    "unpivot",
    "copy",
    "any",
    "cross",
    "for",
)
# Words the tokenizer reads as plain names (VAR) that sqlglot's parser reads as a prefix operator: next to a dot they
# need the retry that quotes every word (`parse_sql_ast`), not only the ones the tokenizer marks as keywords.
PARSER_ONLY_KEYWORDS = ("connect_by_root",)
_DIALECT_OF = {
    "sqlite": Dialect.SQLITE,
    "postgres": Dialect.POSTGRES,
    "mysql": Dialect.MYSQL,
    "mariadb": Dialect.MYSQL,
}


def _registers_group_by(engine: str, names: Sequence[str]) -> Optional[str]:
    """None when `SELECT <names>, COUNT(*) FROM t GROUP BY <names>` compiles, else the refusal text."""
    keys = ", ".join(_quote(n, engine) for n in names)
    columns = ", ".join(f"{_quote(n, engine)} INT" for n in names)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            generate_materialized_view(
                f"CREATE TABLE t (id INT PRIMARY KEY, {columns}, v INT);",
                f"CREATE VIEW mv AS SELECT {keys}, COUNT(*) AS n, COUNT(v) AS c FROM t GROUP BY {keys}",
                dialect=engine,
                ignore_limitations=True,
            )
    except Exception as exc:  # noqa: BLE001 - the refusal is the result
        return str(exc)[:100]
    return None


def _refused_group_names(engine: str, names: Sequence[str]) -> List[Tuple[str, str]]:
    """The names a GROUP BY refuses: one registration per batch, and only a batch that fails is halved until the
    refused names are alone."""
    refused: List[Tuple[str, str]] = []
    pending = list(_chunks(names, 50))
    while pending:
        batch = pending.pop()
        reason = _registers_group_by(engine, batch)
        if reason is None:
            continue
        if len(batch) == 1:
            refused.append((batch[0], reason))
            continue
        half = len(batch) // 2
        pending.extend((batch[:half], batch[half:]))
    return sorted(refused)


def _words_read_differently(dialect: Dialect) -> List[str]:
    """The words a group key can tell from any other name: those the SQL reader tokenizes as keywords, those the
    generator quotes, and an even spread of the rest (a word that is none of these is read and written exactly as
    an ordinary name is, and registering one costs ~12 ms)."""
    special = {
        *BARE_UNSAFE_NAMES[dialect.value],
        *(w.lower() for w in _SQL_RESERVED_KEYWORDS),
        *STATEMENT_WORDS,
    }
    special_words: List[str] = []
    ordinary: List[str] = []
    for word in sorted({*KEYWORDS, *KNOWN_BAD}):
        is_keyword = any(
            t.token_type != SQLGlotTokenType.VAR
            for t in _tokenize_column_def(word, dialect)
        )
        (special_words if is_keyword or word in special else ordinary).append(word)
    return sorted({*special_words, *ordinary[::20]})


class OfflineGroupKeys(unittest.TestCase):
    def _assert_registers(self, engine: str) -> None:
        refused = _refused_group_names(
            engine, _words_read_differently(_DIALECT_OF[engine.split(":")[0]])
        )
        self.assertEqual(
            refused[:8], [], f"{engine}: {len(refused)} keyword name(s) refused"
        )

    def test_sqlite_group_by_on_a_keyword_named_column_is_not_refused(self) -> None:
        self._assert_registers("sqlite")

    def test_postgres_group_by_on_a_keyword_named_column_is_not_refused(self) -> None:
        self._assert_registers("postgres:17")

    def test_mysql_group_by_on_a_keyword_named_column_is_not_refused(self) -> None:
        self._assert_registers("mysql:8.4")

    def test_mariadb_group_by_on_a_command_or_statement_word_is_not_refused(
        self,
    ) -> None:
        self._assert_registers_words(
            "mariadb:11.4",
            (
                "start",
                "merge",
                "truncate",
                "charset",
                "copy",
                "cache",
                "pivot",
                "execute",
                "begin",
            ),
        )

    def _assert_registers_words(self, engine: str, words: Sequence[str]) -> None:
        refused = [
            (w, r) for w in words if (r := _registers_group_by(engine, [w])) is not None
        ]
        self.assertEqual(refused, [], engine)


def _read(text: str, dialect: Dialect) -> Optional[sqlglot_exp.Expr]:
    """The expression a fragment is read as, or None when it is not readable (a failed test, not an error)."""
    try:
        return parse_sql_ast(text, dialect)
    except (sqlglot.errors.SqlglotError, UnsupportedMaterializedViewError):
        return None


def _statement_parse(text: str, dialect: Dialect) -> Optional[sqlglot_exp.Expr]:
    """What sqlglot makes of `text` read as a statement (None when it refuses): the oracle for a word that
    begins a statement there."""
    try:
        return sqlglot.parse_one(text, read=_DIALECT_NAME[dialect])
    except sqlglot.errors.SqlglotError:
        return None


_DIALECT_NAME = {Dialect.SQLITE: "sqlite", Dialect.POSTGRES: "postgres", Dialect.MYSQL: "mysql"}


class QualifiedKeywordGroupKeys(unittest.TestCase):
    """A keyword as a table alias is a qualifier of a group key: ``SELECT start.k ... FROM t AS start GROUP BY
    start.k``. The key is cut out of the view and read again on its own; read as a statement ``start.k`` is
    nothing (``start`` begins a transaction), and the parser refuses a keyword as a qualifier."""

    ENGINES = {
        "sqlite": Dialect.SQLITE,
        "postgres:17": Dialect.POSTGRES,
        "mysql:8.4": Dialect.MYSQL,
        "mariadb:11.4": Dialect.MYSQL,
    }
    SCHEMA = "CREATE TABLE ta (id INT PRIMARY KEY, k INT, v INT);"

    @staticmethod
    def _view(word: str, key: str) -> str:
        return f"SELECT {key.format(w=word)}, COUNT(*) AS n FROM ta AS {word} GROUP BY {key.format(w=word)}"

    def _words(self, dialect: Dialect) -> List[str]:
        """The words a fragment is misread in: ``<word>.k`` is not a column of that qualifier when read alone."""
        import sqlglot

        sg = {
            Dialect.SQLITE: "sqlite",
            Dialect.POSTGRES: "postgres",
            Dialect.MYSQL: "mysql",
        }[dialect]
        out = []
        # A word the server itself rejects as a bare name has to be quoted by whoever writes the view.
        for word in sorted(
            {*KEYWORDS, *KNOWN_BAD}
            - set(BARE_UNSAFE_NAMES[dialect.value])
        ):
            try:
                node = sqlglot.parse_one(f"{word}.k", read=sg)
            except sqlglot.errors.SqlglotError:
                node = None
            if not (isinstance(node, sqlglot_exp.Column) and node.table == word):
                out.append(word)
        return out

    def _command_words(self, dialect: Dialect) -> List[str]:
        """The words whose statement-level parse is an unparsed command (``if.k`` is an ``IF`` command to sqlglot,
        ``vacuum + 1`` a ``VACUUM`` one) although the word is a plain name in the select list it was cut out of."""
        found = []
        for word in self._words(dialect):
            if any(
                isinstance(_statement_parse(f"{word}{rest}", dialect), sqlglot_exp.Command)
                for rest in (".k", " + 1")
            ):
                found.append(word)
        return found

    def test_a_group_key_qualified_by_a_keyword_alias_is_not_refused_as_underivable(
        self,
    ) -> None:
        for engine, dialect in self.ENGINES.items():
            words = self._words(dialect)
            self.assertGreater(len(words), 10, engine)
            # Registering one view costs ~10 ms: the statement words the reader is for, every word that parses as
            # a command, and an even spread of the rest (every word is read by the cheaper tests below).
            words = sorted(
                {
                    *(w for w in words if w in STATEMENT_WORDS or w in PARSER_ONLY_KEYWORDS),
                    *self._command_words(dialect),
                    *words[:: max(1, len(words) // 8)],
                }
            )
            refused: List[Tuple[str, str]] = []
            for word, key, k_type in itertools.product(
                words, ("{w}.k", "{w}.k + 1"), ("INT", "TEXT")
            ):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    try:
                        generate_materialized_view(
                            self.SCHEMA.replace("k INT", f"k {k_type}"),
                            f"CREATE VIEW mv AS {self._view(word, key)}",
                            dialect=engine,
                            ignore_limitations=True,
                        )
                    except Exception as exc:  # noqa: BLE001 - the refusal text is the result
                        refused.append((f"{word} / {key} / {k_type}", str(exc)[:100]))
            self.assertEqual(refused, [], engine)

    def test_a_keyword_qualifier_is_read_at_any_depth_beside_a_dot(self) -> None:
        """A keyword written next to a dot (a qualifier at any depth: ``d.glob.k``, or the column after it) is a
        name. A keyword written alone, undotted, is only as readable as sqlglot's parser makes it (TODO)."""
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for word in (
                "start",
                "cache",
                "merge",
                "truncate",
                "execute",
                "charset",
                "uncache",
                "glob",
                "current_date",
                *PARSER_ONLY_KEYWORDS,
            ):
                for text, depth in (
                    (f"{word}.k", 1),
                    (f"d.{word}.k", 2),
                    (f"c.d.{word}.k", 3),
                    (f"{word}.k + 1", 1),
                    (f"c.{word}.{word}", 2),
                ):
                    with self.subTest(dialect=dialect.value, text=text):
                        node = _read(text, dialect)
                        assert node is not None, text
                        columns = list(node.find_all(sqlglot_exp.Column))
                        self.assertEqual(len(columns), 1, text)
                        parts = [p.name for p in columns[0].parts]
                        self.assertEqual(
                            parts, text.replace(" + 1", "").split("."), text
                        )

    def test_a_word_that_parses_as_a_command_is_an_expression_where_the_select_list_has_it(self) -> None:
        """``if.k`` and ``if + 1`` are an ``IF`` command to the statement parser, a column and a sum in the select
        list they were cut out of: whatever ``SELECT <fragment>`` reads as one projection, the fragment is, and
        that includes the alias the item carries (``if.k AS x``: the reading with the first word quoted refuses an
        alias, the reading as the projection it was cut out of does not)."""
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            command_words = self._command_words(dialect)
            if dialect != Dialect.MYSQL:  # IF is a function in MySQL, not a statement
                self.assertIn("if", command_words, dialect)
            self.assertGreater(len(command_words), 4, dialect)
            for word in command_words:
                for text in (f"{word}.k", f"{word} + 1", f"d.{word}.k", f"{word}.k AS x"):
                    wrapped = _statement_parse(f"SELECT {text}", dialect)
                    if (
                        not isinstance(wrapped, sqlglot_exp.Select)
                        or len(wrapped.expressions) != 1
                        or {key for key, value in wrapped.args.items() if value is not None} != {"expressions"}
                    ):
                        continue  # the parser does not read it as one projection either: nothing to compare
                    with self.subTest(dialect=dialect.value, text=text):
                        node = _read(text, dialect)
                        assert node is not None, text
                        self.assertEqual(
                            [[p.name for p in c.parts] for c in node.find_all(sqlglot_exp.Column)],
                            [[p.name for p in c.parts] for c in wrapped.expressions[0].find_all(sqlglot_exp.Column)],
                            text,
                        )

    def test_a_key_qualified_by_a_command_word_is_classified_not_given_up_on(self) -> None:
        """The key class of ``begin.k + 1`` is that of ``t.k + 1`` (same column): a key that cannot be read is
        classified unknown, and an unknown key falls back to a full refresh of the view."""
        column = ColumnDef(name="k", data_type="INTEGER")
        for dialect, classify in ((Dialect.SQLITE, classify_sqlite_key), (Dialect.MYSQL, classify_mysql_key)):
            words = {*self._command_words(dialect), *STATEMENT_WORDS} - set(BARE_UNSAFE_NAMES[dialect.value])
            self.assertGreater(len(words), 6, dialect)
            unclassified = [
                text
                for word in sorted(words)
                for rest in (".k", ".k + 1")
                for text in (f"{word}{rest}",)
                if classify(text, lambda _node: column) != classify(f"t{rest}", lambda _node: column)
            ]
            self.assertEqual(unclassified, [], dialect)
            self.assertIsNot(classify("t.k", lambda _node: column).kind, KeyKind.UNKNOWN, dialect)

    def test_every_word_a_server_accepts_bare_is_a_qualifier_when_written_before_a_dot(self) -> None:
        """Every word, not a sample: a word that no measured server version rejects as a bare name (the fixture is
        what the servers said) is a table alias that qualifies a column in the view, so the key ``<word>.k`` cut out
        of it reads as column ``k`` of that qualifier in every dialect, whether the tokenizer, the parser or neither
        takes the word for a keyword (``connect_by_root`` is a name to the tokenizer and an operator to the parser)."""
        rejected: dict[str, set[str]] = {}
        for key, entry in measured_bare_unsafe_words().items():
            rejected.setdefault(key.split(":")[0], set()).update(entry["words"])
        for family, dialect in (("sqlite", Dialect.SQLITE), ("postgres", Dialect.POSTGRES), ("mariadb", Dialect.MYSQL)):
            families = {f for f, d in _FAMILY_DIALECT.items() if d == dialect}
            accepted = sorted({*KEYWORDS, *KNOWN_BAD} - set().union(*(rejected.get(f, set()) for f in families)))
            self.assertGreater(len(accepted), 500, family)
            unread = []
            for word in accepted:
                node = _read(f"{word}.k", dialect)
                if not (isinstance(node, sqlglot_exp.Column) and node.table == word and node.name == "k"):
                    unread.append(word)
            self.assertEqual(unread, [], family)

    def test_a_keyword_is_quoted_on_either_side_of_a_dot_and_nowhere_else(self) -> None:
        """Exactly the keyword tokens next to a dot are quoted, in the spelling the server reads (PostgreSQL
        folds the unquoted word, the other dialects keep it), and the text between them is untouched."""
        cases = {
            # text -> (SQLite, PostgreSQL, MySQL)
            "glob.k": ('"glob".k', '"glob".k', "`glob`.k"),
            "t.glob": ('t."glob"', 't."glob"', "t.`glob`"),
            "a.glob.k": ('a."glob".k', 'a."glob".k', "a.`glob`.k"),
            "Glob.K": ('"Glob".K', '"glob".K', "`Glob`.K"),
            "glob.glob": ('"glob"."glob"', '"glob"."glob"', "`glob`.`glob`"),
            "glob + t.k": ("glob + t.k", "glob + t.k", "glob + t.k"),
            "t.k + glob": ("t.k + glob", "t.k + glob", "t.k + glob"),
            "x.k + 1": ("x.k + 1", "x.k + 1", "x.k + 1"),
        }
        for text, expected in cases.items():
            for dialect, want in zip((Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL), expected):
                with self.subTest(dialect=dialect.value, text=text):
                    tokens = _tokenize_column_def(text, read=dialect)
                    self.assertEqual(_quote_keywords_next_to_dots(text, tokens, dialect), want)

    def test_a_fragment_with_a_clause_after_the_word_is_not_an_expression(self) -> None:
        """``start FROM t`` is not one projection: whatever follows the expression is a clause of a statement,
        and a fragment is only what a select list holds."""
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for text in ("start FROM t", "cache WHERE 1", "execute ORDER BY k", "merge LIMIT 1", "start.k FROM t"):
                with self.subTest(dialect=dialect.value, text=text):
                    self.assertIsNone(parse_sql_expression_fragment(text, dialect))

    def test_a_script_keeps_its_commands_so_that_a_statement_is_split_at_its_semicolon(self) -> None:
        """What follows a command word to the end of its statement is not tokenized (an unbalanced parenthesis
        there does not swallow the next statement)."""
        for dialect in (Dialect.SQLITE, Dialect.MYSQL):
            self.assertEqual(
                _split_top_level("EXECUTE foo(1; CREATE VIEW v AS SELECT 1", ";", dialect=dialect),
                ["EXECUTE foo(1", "CREATE VIEW v AS SELECT 1"],
                dialect,
            )

    def test_a_dot_that_starts_a_number_is_not_a_qualifier(self) -> None:
        """``NOT .5`` is a negated number: the keyword before the dot is not a qualifier (and is not quoted)."""
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for text in ("NOT .5 < n", "n > .5 AND NOT .5 > n", "NOT .5", "x IS NOT .5"):
                with self.subTest(dialect=dialect.value, text=text):
                    node = _read(text, dialect)
                    if node is None:
                        continue  # not an expression for the engine either
                    self.assertNotIn("NOT", [p.name for c in node.find_all(sqlglot_exp.Column) for p in c.parts], text)
            view = "CREATE VIEW v AS SELECT k, COUNT(*) AS n FROM ta GROUP BY k HAVING NOT .5 < COUNT(*)"
            self.assertEqual(parseable_statement_text(view, dialect), view, dialect)

    def test_postgres_folds_the_spelling_of_a_keyword_qualifier_it_quotes(self) -> None:
        node = parse_sql_expression_fragment("Glob.K", Dialect.POSTGRES)
        assert node is not None
        # Only the word the reader quotes is folded (a plain `K` is left to the rest of the pipeline).
        self.assertEqual(node.find(sqlglot_exp.Column).parts[0].name, "glob")  # type: ignore[union-attr]

    def test_a_fragment_that_needs_no_such_reading_is_left_to_the_ordinary_parser(
        self,
    ) -> None:
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for text in (
                "t.k",
                "t.k + 1",
                "COUNT(*)",
                "a + b",
                "x IS NULL",
                "'start.k'",
                "`start`.k",
                "d.t.k",
            ):
                with self.subTest(dialect=dialect.value, text=text):
                    self.assertIsNone(parse_sql_expression_fragment(text, dialect))
            for text in (
                "start transaction",
                "merge into t",
                "truncate table t",
                "cache table t",
                "t.* ",
            ):
                with self.subTest(dialect=dialect.value, statement=text):
                    node = parse_sql_expression_fragment(text, dialect)
                    self.assertTrue(
                        node is None or not isinstance(node, sqlglot_exp.Alias), text
                    )

    def test_a_statement_is_quoted_only_where_sqlglot_cannot_read_it_and_only_next_to_a_dot(
        self,
    ) -> None:
        view = "CREATE VIEW mv AS SELECT {w}.k, COUNT(*) AS n FROM ta AS {w} GROUP BY {w}.k"
        for dialect, quote in (
            (Dialect.MYSQL, "`"),
            (Dialect.SQLITE, '"'),
            (Dialect.POSTGRES, '"'),
        ):
            with self.subTest(dialect=dialect.value):
                # readable as written: returned as written, whatever the words are
                plain = view.format(w="x")
                self.assertEqual(parseable_statement_text(plain, dialect), plain)
                # not readable (glob.k): the qualifiers are quoted, the alias is left as the user wrote it
                text = parseable_statement_text(
                    view.format(
                        w="charset" if dialect == Dialect.MYSQL else "partitioned_by"
                    ),
                    dialect,
                )
                word = "charset" if dialect == Dialect.MYSQL else "partitioned_by"
                self.assertEqual(
                    text,
                    f"CREATE VIEW mv AS SELECT {quote}{word}{quote}.k, COUNT(*) AS n FROM ta AS {word} GROUP BY {quote}{word}{quote}.k",
                )
        # a word the tokenizer reads as a plain name that the parser reads as a keyword (a MySQL SELECT modifier)
        modifier = parseable_statement_text(
            view.format(w="sql_no_cache"), Dialect.MYSQL
        )
        self.assertIn("`sql_no_cache`.`k`", modifier)
        self.assertIn("AS sql_no_cache GROUP BY", modifier)
        # PostgreSQL folds a word it quotes, as it folds the word it did not
        self.assertIn(
            '"partitioned_by".k',
            parseable_statement_text(view.format(w="Partitioned_By"), Dialect.POSTGRES),
        )
        # a statement quoting cannot help is returned as written (its refusal names what the user wrote)
        for broken in (
            "CREATE VIEW mv AS SELECT (((",
            "CREATE VIEW mv AS SELECT charset.k FROM (((",
        ):
            self.assertEqual(parseable_statement_text(broken, Dialect.MYSQL), broken)
        # a keyword next to a dot that the parser reads as it stands is left as written
        readable = "CREATE VIEW mv AS SELECT t.key, t.year FROM ta AS t"
        self.assertEqual(parseable_statement_text(readable, Dialect.MYSQL), readable)

    def test_a_list_that_starts_with_a_command_word_is_split_at_its_commas(
        self,
    ) -> None:
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for word in ("execute", "prepare", "savepoint", "call", "start", "replace"):
                for head in (word, f"{word}.k"):
                    with self.subTest(dialect=dialect.value, head=head):
                        self.assertEqual(
                            _split_top_level(
                                f"{head}, COUNT(*) AS n, MAX(v)", ",", dialect=dialect
                            ),
                            [head, "COUNT(*) AS n", "MAX(v)"],
                        )

    def test_a_statement_word_alone_or_in_an_expression_is_a_column(self) -> None:
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for word in ("start", "cache", "merge", "truncate", "execute"):
                for text, kind in (
                    (f"{word} + 1", sqlglot_exp.Add),
                    (f"{word} IS NULL", sqlglot_exp.Is),
                    (f"UPPER({word})", sqlglot_exp.Upper),
                ):
                    with self.subTest(dialect=dialect.value, text=text):
                        node = _read(text, dialect)
                        self.assertIsInstance(node, kind)
                        self.assertEqual(
                            [c.name for c in node.find_all(sqlglot_exp.Column)], [word]
                        )


class BareWordTests(unittest.TestCase):
    """A fragment that is one bare word is an expression, never a statement."""

    DIALECTS = (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL)

    def test_statement_and_command_words_are_columns(self) -> None:
        for dialect in self.DIALECTS:
            for word in (
                "start",
                "cache",
                "execute",
                "merge",
                "truncate",
                "copy",
                "begin",
                "fetch",
                "charset",
                "force",
            ):
                with self.subTest(dialect=dialect.value, word=word):
                    node = _read(word, dialect)
                    self.assertIsInstance(node, sqlglot_exp.Column)
                    self.assertEqual(node.name, word)
                    self.assertTrue(_is_simple_column_expr(word, dialect))

    def test_keyword_values_and_niladic_functions_are_not_columns(self) -> None:
        for dialect in self.DIALECTS:
            for word, kinds in (
                ("null", (sqlglot_exp.Null,)),
                ("true", (sqlglot_exp.Boolean,)),
                ("false", (sqlglot_exp.Boolean,)),
                ("current_date", (sqlglot_exp.Func,)),
                ("current_timestamp", (sqlglot_exp.Func,)),
            ):
                with self.subTest(dialect=dialect.value, word=word):
                    node = parse_sql_ast(word, dialect)
                    self.assertIsInstance(node, kinds)
                    self.assertFalse(_is_simple_column_expr(word, dialect))

    def test_a_quoted_word_and_a_qualified_word_stay_columns(self) -> None:
        self.assertIsInstance(
            parse_sql_ast("`start`", Dialect.MYSQL), sqlglot_exp.Column
        )
        self.assertIsInstance(
            parse_sql_ast('"cache"', Dialect.POSTGRES), sqlglot_exp.Column
        )
        self.assertIsInstance(
            parse_sql_ast("t.start", Dialect.MYSQL), sqlglot_exp.Column
        )

    def test_more_than_one_word_is_still_parsed_as_written(self) -> None:
        node = parse_sql_ast("1 + start", Dialect.MYSQL)
        self.assertIsInstance(node, sqlglot_exp.Add)
        self.assertIsInstance(node.args["expression"], sqlglot_exp.Column)
        self.assertNotIsInstance(
            parse_sql_ast("START TRANSACTION", Dialect.MYSQL), sqlglot_exp.Column
        )


class SelectItemAliasTests(unittest.TestCase):
    """A select item that starts with a command word (``execute AS x``) keeps its expression and its alias."""

    @staticmethod
    def _command_words(dialect: Dialect) -> List[str]:
        tokenizer = sqlglot.Dialect.get_or_raise(_sqlglot_dialect(dialect)).tokenizer_class
        return sorted(
            word.lower()
            for word, token_type in tokenizer.KEYWORDS.items()
            if token_type in tokenizer.COMMANDS and " " not in word and word.lower() != "fetch"  # FETCH: a clause, refused
        )

    def test_the_expression_of_an_aliased_item_does_not_swallow_the_alias(self) -> None:
        for dialect in (Dialect.SQLITE, Dialect.MYSQL, Dialect.POSTGRES):
            words = self._command_words(dialect)
            self.assertGreaterEqual(len(words), 9, words)  # the words come from the tokenizer, not from this test
            for word in words:
                for item, expression in ((f"{word} AS x", word), (f"{word} x", word), (f"{word} + 1 AS x", f"{word} + 1")):
                    with self.subTest(dialect=dialect.value, item=item):
                        parsed = _parse_select_item(item, 0, dialect)
                        self.assertEqual((parsed.alias, parsed.raw_expr.strip().lower()), ("x", expression))

    def test_the_generated_trigger_names_the_aliased_command_word_column(self) -> None:
        for dialect, version, word in ((Dialect.MYSQL, "mysql:8.4", "execute"), (Dialect.SQLITE, "sqlite", "call")):
            with self.subTest(dialect=dialect.value, word=word):
                plan = generate_materialized_view(
                    f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, {word} INTEGER);",
                    f"CREATE VIEW v AS SELECT g, {word} AS x FROM t;",
                    dialect=dialect,
                    engine_version=version,
                    accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"] if dialect == Dialect.MYSQL else [],
                )
                text = "\n".join(plan.trigger_ddls)
                self.assertNotIn(" AS,", text)
                self.assertNotIn(" AS)", text)


class NativeSqliteGroupKeys(unittest.TestCase):
    def test_group_keys_named_like_keywords_equal_the_live_view(self) -> None:
        for chunk_no, chunk in enumerate(
            _chunks(_words_read_differently(Dialect.SQLITE), 10)
        ):
            conn = sqlite3.connect(":memory:")
            cols = ", ".join(f'"{n}" INTEGER' for n in chunk)
            conn.execute(f"CREATE TABLE t (id INTEGER PRIMARY KEY, {cols}, v INTEGER)")
            conn.commit()
            keys = ", ".join(f'"{n}"' for n in chunk)
            view = (
                f"SELECT {keys}, COUNT(*) AS n, COUNT(v) AS cv FROM t GROUP BY {keys}"
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                MaterializedViewManager(
                    conn, dialect=Dialect.SQLITE, ignore_limitations=True
                ).register_view(f"CREATE VIEW mv AS {view};")
            self._assert_equal(conn, view, f"chunk {chunk_no} empty")
            width = len(chunk)
            rows = [
                (
                    i,
                    *[(i + j) % 3 if (i + j) % 7 else None for j in range(width)],
                    i % 4 or None,
                )
                for i in range(1, 25)
            ]
            conn.executemany(
                f"INSERT INTO t VALUES ({', '.join('?' * (width + 2))})", rows
            )
            conn.commit()
            self._assert_equal(conn, view, f"chunk {chunk_no} insert")
            conn.execute(f'UPDATE t SET "{chunk[0]}" = 9 WHERE id % 3 = 0')
            conn.execute("DELETE FROM t WHERE id % 5 = 0")
            conn.commit()
            self._assert_equal(conn, view, f"chunk {chunk_no} update/delete")
            conn.close()

    def _assert_equal(self, conn: sqlite3.Connection, view: str, tag: str) -> None:
        got = sorted(conn.execute("SELECT * FROM mv").fetchall(), key=repr)
        want = sorted(conn.execute(view).fetchall(), key=repr)
        self.assertEqual(got, want, tag)


class NativeSqliteQualifiedGroupKeys(unittest.TestCase):
    """A table alias (or table) named like a command or statement word (``execute``, ``prepare``, ``savepoint``,
    ``start``, ``if``) is a qualifier in the view and in every statement the maintenance writes from it:
    base-table writes after the registration must keep the view equal to the live view (the qualifier was left as
    ``execute.k`` in the trigger body of the INSERT, and every write to the base table then failed)."""

    WORDS = (
        *STATEMENT_WORDS,
        "execute",
        "prepare",
        "savepoint",
        "show",
        "fetch",
        "rename",
        "replace",
        "set",
        "begin",
        "explain",
        "if",
    )
    STATEMENTS = (
        "INSERT INTO {t} VALUES (1, 1, 5), (2, 1, 7), (3, NULL, 9), (4, 2, NULL)",
        "UPDATE {t} SET k = 2 WHERE id = 1",
        "UPDATE {t} SET v = v + 1",
        "DELETE FROM {t} WHERE id = 2",
        "INSERT INTO {t} VALUES (5, 2, 3)",
    )

    # Words that sqlglot cannot read as a table name written bare (``FROM cross``, ``FROM glob``): a known limit
    # of the reader (TODO: undotted keywords), not what this test is about.
    UNREADABLE_AS_TABLE = ("cross", "for", "glob", "partitioned_by", "uncache")

    def _failure(self, table: str, live: str, tag: str) -> Optional[str]:
        """None when the view registers over a base table `table` and equals `live` after every write."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, k INTEGER, v INTEGER)')
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                MaterializedViewManager(conn, dialect=Dialect.SQLITE, ignore_limitations=True).register_view(
                    f"CREATE VIEW mv AS {live};"
                )
            for statement in self.STATEMENTS:
                statement = statement.format(t=f'"{table}"')
                conn.execute(statement)
                conn.commit()
                got = sorted(conn.execute("SELECT * FROM mv").fetchall(), key=repr)
                want = sorted(conn.execute(live).fetchall(), key=repr)
                if got != want:
                    return f"{tag}: differs after {statement}"
        except Exception as exc:  # noqa: BLE001 - the failure is the result
            return f"{tag}: {type(exc).__name__}: {str(exc)[:80]}"
        finally:
            conn.close()
        return None

    def _the_engine_reads(self, table: str, live: str) -> bool:
        conn = sqlite3.connect(":memory:")
        conn.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, k INTEGER, v INTEGER)')
        try:
            conn.execute(live)
        except sqlite3.OperationalError:
            return False  # the engine does not read the word bare either: the user has to quote it
        finally:
            conn.close()
        return True

    def test_a_group_key_qualified_by_a_keyword_alias_equals_the_live_view_after_writes(
        self,
    ) -> None:
        tried: List[str] = []
        failures: List[str] = []
        for word in sorted(set(self.WORDS)):
            for shape, table, live in (
                (
                    "alias",
                    "t",
                    f"SELECT {word}.k, COUNT(*) AS n, MAX({word}.v) AS m FROM t AS {word} GROUP BY {word}.k",
                ),
                (
                    "table",
                    word,
                    f"SELECT {word}.k + 1 AS g, COUNT(*) AS n FROM {word} GROUP BY {word}.k + 1",
                ),
            ):
                if not self._the_engine_reads(table, live) or (
                    shape == "table" and word in self.UNREADABLE_AS_TABLE
                ):
                    continue
                tried.append(f"{shape}:{word}")
                failure = self._failure(table, live, f"{shape}:{word}")
                if failure:
                    failures.append(failure)
        self.assertEqual(failures, [])
        self.assertGreater(len(tried), 24, tried)
        for word in ("execute", "prepare", "savepoint", "if"):
            self.assertIn(f"alias:{word}", tried)
        self.assertIn("table:if", tried)

    def test_a_numeric_literal_after_a_keyword_is_not_read_as_a_qualified_name(self) -> None:
        """``NOT .5`` was read as the column ``"NOT".5``: a syntax error in the maintenance statements."""
        for having in ("NOT .5 < COUNT(*)", "COUNT(*) > .5 AND NOT .5 > COUNT(*)"):
            live = f"SELECT k, COUNT(*) AS n FROM t GROUP BY k HAVING {having}"
            self.assertIsNone(self._failure("t", live, having), having)


@unittest.skipUnless(mysql_dsn(), "MYSQL_DSN not set (native MySQL/MariaDB only)")
class NativeMysqlGroupKeys(MysqlServerMixin, unittest.TestCase):
    # A registration with this many keys is the most MySQL accepts in a primary key (16 parts, one of them the
    # canonical key). Registration of every word is checked offline; natively the known-bad words and every
    # fifth word of the server's own list (about 30 registrations instead of 125) must equal the live view.
    KEYS_PER_VIEW = 14

    def test_group_keys_named_like_keywords_equal_the_live_view(self) -> None:
        sample = sorted({*KNOWN_BAD, *self.names[::5]})
        for chunk_no, chunk in enumerate(_chunks(sample, self.KEYS_PER_VIEW)):
            conn = self._connect()
            cur = conn.cursor()
            cur.execute("DROP TABLE IF EXISTS kw_t")
            cols = ", ".join(f"`{n}` INT" for n in chunk)
            cur.execute(
                f"CREATE TABLE kw_t (id INT PRIMARY KEY, {cols}, v INT) ENGINE=InnoDB"
            )
            conn.commit()
            keys = ", ".join(f"`{n}`" for n in chunk)
            live = (
                f"SELECT {keys}, COUNT(*) AS n, SUM(v) AS s FROM kw_t GROUP BY {keys}"
            )
            mgr = MaterializedViewManager(
                conn, dialect=Dialect.MYSQL, ignore_limitations=True
            )
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view(f"CREATE VIEW kw_v AS {live};")
                self._equal(cur, "kw_v", live, f"chunk {chunk_no} empty")
                width = len(chunk)
                rows = [
                    (
                        i,
                        *[(i + j) % 3 if (i + j) % 7 else None for j in range(width)],
                        i % 4 or None,
                    )
                    for i in range(1, 25)
                ]
                cur.executemany(
                    f"INSERT INTO kw_t VALUES ({', '.join(['%s'] * (width + 2))})", rows
                )
                conn.commit()
                self._equal(cur, "kw_v", live, f"chunk {chunk_no} insert")
                cur.execute(f"UPDATE kw_t SET `{chunk[0]}` = 9 WHERE id % 3 = 0")
                cur.execute("DELETE FROM kw_t WHERE id % 5 = 0")
                conn.commit()
                self._equal(cur, "kw_v", live, f"chunk {chunk_no} update/delete")
            finally:
                conn.rollback()
                self._drop(mgr, cur, "kw_v")
                conn.commit()
                conn.close()


@unittest.skipUnless(mysql_dsn(), "MYSQL_DSN not set (native MySQL/MariaDB only)")
class NativeMysqlQualifiedGroupKeys(MysqlServerMixin, unittest.TestCase):
    """``SELECT start.k, COUNT(*) FROM t AS start GROUP BY start.k``: the server reads the keyword as the alias
    it is, so the view must register and stay equal to the live view (it was refused as underivable)."""

    def test_a_group_key_qualified_by_a_keyword_alias_equals_the_live_view(
        self,
    ) -> None:
        conn = self._connect()
        cur = conn.cursor()
        tried = 0
        # OLD and NEW are the trigger records: an alias of that name is refused by design (an explicit refusal).
        for word in sorted({*STATEMENT_WORDS, *self.names[::30]} - {"new", "old"}):
            live = f"SELECT {word}.k, COUNT(*) AS n, MAX(v) AS m FROM kw_t AS {word} GROUP BY {word}.k"
            cur.execute("DROP TABLE IF EXISTS kw_t")
            cur.execute(
                "CREATE TABLE kw_t (id INT PRIMARY KEY, k INT, v INT) ENGINE=InnoDB"
            )
            try:
                cur.execute(live)
            except self._pymysql.err.ProgrammingError as exc:
                if exc.args[0] != 1064:  # the server reads it, or it is a real problem
                    raise
                continue  # the server itself does not read the word bare as an alias: it has to be quoted
            tried += 1
            mgr = MaterializedViewManager(
                conn, dialect=Dialect.MYSQL, ignore_limitations=True
            )
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view(f"CREATE VIEW kw_v AS {live};")
                self._equal(cur, "kw_v", live, f"{word}: empty")
                cur.executemany(
                    "INSERT INTO kw_t VALUES (%s, %s, %s)",
                    [
                        (i, (i % 3) if i % 7 else None, i % 4 or None)
                        for i in range(1, 25)
                    ],
                )
                conn.commit()
                self._equal(cur, "kw_v", live, f"{word}: insert")
                cur.execute("UPDATE kw_t SET k = 9 WHERE id % 3 = 0")
                cur.execute("DELETE FROM kw_t WHERE id % 5 = 0")
                conn.commit()
                self._equal(cur, "kw_v", live, f"{word}: update/delete")
            finally:
                conn.rollback()
                self._drop(mgr, cur, "kw_v")
                conn.commit()
        conn.close()
        self.assertGreater(tried, 20)


if __name__ == "__main__":
    unittest.main()

    def test_a_numeric_literal_after_a_keyword_is_not_read_as_a_qualified_name(self) -> None:
        """``HAVING NOT .5 < COUNT(*)`` was read as the column ``NOT`.5``: a syntax error at the first write."""
        conn = self._connect()
        cur = conn.cursor()
        for number, having in enumerate(("NOT .5 < COUNT(*)", "COUNT(*) > .5 AND NOT .5 > COUNT(*)")):
            live = f"SELECT k, COUNT(*) AS n FROM kw_t GROUP BY k HAVING {having}"
            cur.execute("DROP TABLE IF EXISTS kw_t")
            cur.execute("CREATE TABLE kw_t (id INT PRIMARY KEY, k INT, v INT) ENGINE=InnoDB")
            mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view(f"CREATE VIEW kw_v AS {live};")
                cur.executemany("INSERT INTO kw_t VALUES (%s, %s, %s)", [(i, i % 3, i) for i in range(1, 12)])
                conn.commit()
                self._equal(cur, "kw_v", live, f"having {number}: insert")
                cur.execute("UPDATE kw_t SET k = 7 WHERE id % 2 = 0")
                conn.commit()
                self._equal(cur, "kw_v", live, f"having {number}: update")
            finally:
                conn.rollback()
                self._drop(mgr, cur, "kw_v")
                conn.commit()
        conn.close()


class OperandAndUnreadableTextTests(unittest.TestCase):
    def test_operand_parenthesizes_what_the_reader_reads_and_what_it_cannot_read(self) -> None:
        import types

        host = cast(Any, types.SimpleNamespace(dialect=Dialect.MYSQL))
        operand = DialectBaseMixin._operand
        self.assertEqual(operand(host, "replace(a, 'x', 'y') + 1"), "(replace(a, 'x', 'y') + 1)")
        self.assertEqual(operand(host, "replace(a, 'x', 'y')"), "replace(a, 'x', 'y')")
        self.assertEqual(operand(host, "NOT replace(a, 'x', 'y')"), "(NOT replace(a, 'x', 'y'))")
        self.assertEqual(operand(host, "start"), "start")
        try:
            wrapped = operand(host, "execute foo bar")
        except UnsupportedMaterializedViewError as exc:
            self.fail(f"text sqlglot cannot read is parenthesized, not refused: {exc}")
        self.assertEqual(wrapped, "(execute foo bar)")

    def test_unreadable_statement_text_is_an_unknown_key(self) -> None:
        for classify in (lambda sql, resolve: classify_mysql_key(sql, resolve, Dialect.MYSQL),):
            with self.subTest():
                try:
                    key = classify("execute foo bar", lambda c: None)
                except UnsupportedMaterializedViewError as exc:
                    self.fail(f"text sqlglot cannot read is an unknown key, not a refusal: {exc}")
                self.assertEqual(key.kind, KeyKind.UNKNOWN, key)


class CommandFirstWordTests(unittest.TestCase):
    """``if`` is no statement start, yet sqlglot's statement parser keeps ``if > 1`` as an unparsed Command (``IF``
    is a function name to it, with no argument list): read as the projection it was cut out of, the first word is
    a column name, as it is anywhere in an expression."""

    _DIALECTS = (Dialect.SQLITE, Dialect.MYSQL, Dialect.POSTGRES)

    def test_a_comparison_with_if_is_an_expression_in_every_dialect(self) -> None:
        for dialect in self._DIALECTS:
            for sql, node_type in (("if > 1", sqlglot_exp.GT), ("if = 1", sqlglot_exp.EQ), ("if AND k", sqlglot_exp.And), ("if > 1 AND k", sqlglot_exp.And)):
                with self.subTest(dialect=dialect.name, sql=sql):
                    try:
                        node = parse_sql_ast(sql, dialect)
                    except (sqlglot.errors.SqlglotError, UnsupportedMaterializedViewError) as exc:
                        self.fail(f"{sql!r} is an expression: {exc}")
                    self.assertIsInstance(node, node_type)

    def test_a_comparison_with_if_and_a_trailing_name_is_no_expression(self) -> None:
        for dialect in self._DIALECTS:
            with self.subTest(dialect=dialect.name), self.assertRaises(UnsupportedMaterializedViewError):
                parse_sql_ast("if > 1 foo", dialect)
