"""The SQLite dialect of ``sqlglot`` as ``matview`` reads and prints it: what the text says is what is printed.

``sqlglot`` normalizes while it parses and while it prints, and for SQLite each normalization it makes of the three
constructs below is another expression. Every path of ``matview`` that parses text of a view and prints it back (the
group key of a view with a LEFT JOIN, a window's ``PARTITION BY``, the filter of a reader view ...) would print a
different one:

* the type of a ``CAST``: SQLite takes any name and gives the result the affinity of the name (``CAST(x AS STRING)`` has
  the NUMERIC affinity, https://sqlite.org/datatype3.html section 3.1). ``sqlglot`` reads the name as one of its own types
  and prints that: ``STRING`` becomes ``TEXT`` (another affinity), ``DATE``, ``DATETIME``, ``TIME`` and ``JSON`` become
  calls of the functions of those names. The parser keeps the tree ``sqlglot`` builds (code that looks at the type of a cast
  keeps working) and records the text of the type in the ``written_type`` meta of the ``Cast``; the generator prints
  ``CAST(value AS <that text>)`` for a ``Cast`` that has it. A ``Cast`` built by code prints as ``sqlglot`` prints it.
* the right operand of ``->`` and ``->>``: ``sqlglot`` reads a text as a JSON path (``'a.b'`` is ``'$.a.b'``), SQLite 3.45
  and later as the name of a member (a text that does not start with ``$``). The operand stays the expression written.
* ``x NOT IN ()``: the tree is that of ``NOT x IN ()`` and is printed so; as the right operand of ``IS`` the first is a test
  of truth and the second a comparison. The parser marks the ``NOT`` of the operator, the generator prints it as written.

The class is named ``SQLite`` and registered by ``sql_frontend`` as the one ``sqlglot`` finds for ``read="sqlite"`` and
``dialect="sqlite"``: there is no path that prints with the other.
"""

from __future__ import annotations

from typing import Optional

from sqlglot import TokenType
from sqlglot import exp as sqlglot_exp
from sqlglot.dialects.sqlite import SQLite as _SQLite
from sqlglot.generators.sqlite import SQLiteGenerator
from sqlglot.parsers.sqlite import SQLiteParser

from .engines import ASCII_UPPER

#: meta of a ``Cast``: the text of its type as it was written
WRITTEN_TYPE = "written_type"
#: meta of the ``Not`` that is the ``NOT`` of ``x NOT IN`` (``NOT x IN`` has the same tree)
POSTFIX_NOT = "postfix_not"


def written_type_text(tokens: list) -> str:
    """The text of the tokens of a type name: an identifier keeps its quotes, SQLite reads ``"my type"`` as the name."""
    return " ".join(
        '"' + token.text.replace('"', '""') + '"' if token.token_type == TokenType.IDENTIFIER else token.text for token in tokens
    )


def require_arrows_in_the_concat_tier(parser: type) -> None:
    """Fail at import where ``sqlglot`` reads the JSON arrows in another table than this module replaces them in: a builder
    put in the wrong table is read as another expression (``col ->> f(x)`` was, see ``WrittenSQLiteParser``)."""
    arrows = (TokenType.ARROW, TokenType.DARROW)
    concat, column = getattr(parser, "CONCAT_OPERATORS", {}), getattr(parser, "COLUMN_OPERATORS", {})
    if not all(arrow in concat and arrow not in column for arrow in arrows):
        raise RuntimeError(
            f"the installed sqlglot does not read -> and ->> in the CONCAT_OPERATORS tier of {parser.__name__}: "
            "matview/sqlite_dialect.py replaces their builders there and must follow it"
        )


require_arrows_in_the_concat_tier(SQLiteParser)


def fold_written_types(node: sqlglot_exp.Expr) -> None:
    """Spell the type of every ``CAST`` under ``node`` in capitals, in place: SQLite reads a type name without regard to the
    case of its letters (``CAST(a AS text)`` is ``CAST(a AS TEXT)``), so two expressions that differ only in it are one, and
    code that matches expressions by what they print compares them folded. (The written spelling of a ``Cast`` is in its
    meta, which a copy keeps; only the node given is changed.)"""
    for cast in node.find_all(sqlglot_exp.Cast):
        written = cast.meta.get(WRITTEN_TYPE)
        if written is not None:
            cast.meta[WRITTEN_TYPE] = written.translate(ASCII_UPPER)


class WrittenSQLiteParser(SQLiteParser):
    # ``j -> 'a.b'``: sqlglot turns the right operand of a JSON arrow into a JSON path (``'$.a.b'``), which SQLite reads as
    # another key: the operand stays the expression that was written, whatever it is (a key, a path, a column, a number).
    # The arrows are binary operators of the tier of ``||`` (SQLite: left to right, tighter than ``*``): sqlglot's SQLite
    # parser reads that tier in ``CONCAT_OPERATORS`` and removes the arrows from ``COLUMN_OPERATORS``, the table of the
    # operators that follow a column inside the column itself (``col::type``, ``col.field``). In that table the left operand
    # of ``t.j ->> lower(t.a)`` stays the accessor ``Dot(t, j)`` that no column resolves, and ``t.j ->> +0 || t.n`` groups as
    # ``t.j ->> (+0 || t.n)`` (the seventh review's NEW-A: 'no such column: t.j' on every write, and wrong groups). Only the
    # builders are replaced, in the table the arrows are in.
    CONCAT_OPERATORS = {
        **SQLiteParser.CONCAT_OPERATORS,
        TokenType.ARROW: lambda self, this, operand: self.expression(sqlglot_exp.JSONExtract(this=this, expression=operand)),
        TokenType.DARROW: lambda self, this, operand: self.expression(
            sqlglot_exp.JSONExtractScalar(this=this, expression=operand)
        ),
    }

    def _negate_range(self, this: Optional[sqlglot_exp.Expr] = None) -> Optional[sqlglot_exp.Expr]:
        """``x NOT IN (...)`` (and ``NOT BETWEEN``, ``NOT GLOB`` ...): sqlglot reads the NOT that follows the operand as a NOT
        in front of the predicate, which is the tree of ``NOT x IN (...)`` too. SQLite reads them differently (the first is
        the operator ``NOT IN``, the second the operator ``NOT`` applied to the result), so the first is marked."""
        negated = super()._negate_range(this)
        if isinstance(negated, sqlglot_exp.Not):
            negated.meta[POSTFIX_NOT] = True
        return negated

    def _parse_cast(self, strict: bool, safe: Optional[bool] = None) -> sqlglot_exp.Expr:
        start = self._index
        cast = super()._parse_cast(strict, safe)
        if type(cast) is not sqlglot_exp.Cast:
            return cast
        # the type is what follows the last ``AS`` of the tokens of the cast (the type name has none)
        as_tokens = [i for i in range(start, self._index) if self._tokens[i].token_type == TokenType.ALIAS]
        if as_tokens and as_tokens[-1] + 1 < self._index:
            cast.meta[WRITTEN_TYPE] = written_type_text(self._tokens[as_tokens[-1] + 1 : self._index])
        return cast


class _Generator(SQLiteGenerator):
    # sqlglot spells a DECIMAL or NUMERIC type REAL, which has another affinity: ``CAST(x AS NUMERIC)`` keeps an integer an
    # integer, ``CAST(x AS REAL)`` makes it a float. SQLite derives the affinity of a type from its name, and NUMERIC (and
    # DECIMAL, which is what NUMERIC parses to) gives the NUMERIC affinity.
    TYPE_MAPPING = {**SQLiteGenerator.TYPE_MAPPING, sqlglot_exp.DataType.Type.DECIMAL: "NUMERIC"}

    def cast_sql(self, expression: sqlglot_exp.Cast, safe_prefix: Optional[str] = None) -> str:
        written = expression.meta.get(WRITTEN_TYPE)
        if written is None or type(expression) is not sqlglot_exp.Cast:
            return super().cast_sql(expression, safe_prefix)
        return f"CAST({self.sql(expression, 'this')} AS {written})"

    def not_sql(self, expression: sqlglot_exp.Not) -> str:
        # sqlglot prints the operator ``NOT IN`` as the operator ``NOT`` in front of ``IN``, which differs where the right
        # operand of IS is ``x NOT IN ()`` (a test of truth) and ``NOT x IN ()`` (a comparison): the first is printed as written
        inner = expression.this
        if (
            expression.meta.get(POSTFIX_NOT)
            and isinstance(inner, sqlglot_exp.In)
            and not inner.args.get("expressions")
            and all(inner.args.get(key) is None for key in ("query", "unnest", "field"))
        ):
            return f"{self.sql(inner, 'this')} NOT IN ()"
        return super().not_sql(expression)


class SQLite(_SQLite):
    """SQLite as ``sqlglot`` reads it, with the type of every ``CAST`` kept as written (module docstring)."""

    Parser = WrittenSQLiteParser
    Generator = _Generator
