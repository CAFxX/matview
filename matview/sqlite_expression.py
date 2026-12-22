"""Reading and printing an SQLite expression without changing what it means.

``sqlglot`` normalizes while it parses: ``CAST(x AS DATE)`` becomes ``DATE(x)``, ``log10(x)`` becomes ``LOG(10, x)``,
``mod(x, 5)`` becomes ``x % 5``, ``CAST(x AS STRING)`` becomes ``CAST(x AS TEXT)`` (another affinity). Each of those
is a different expression in SQLite, so a generated expression that is printed from a parsed one is not the user's.
Code that edits only some parts of an expression (the comparisons of ``sqlite_trigger_affinity``) must print all
the other parts as they were written.

This module parses and prints with a dialect that keeps, by construction and not by a list of what sqlglot happens to
change:

* every function call as a call of a function of that name (any name, any number of arguments: the call is what the
  engine evaluates, sqlglot's idea of what it means is not needed), and
* the type of a ``CAST`` as the type name that was written (SQLite takes any name; its affinity comes from the name,
  https://sqlite.org/datatype3.html section 3.1, ``sql_frontend._sqlite_type_affinity``).

``test_sqlite_expression_fidelity`` evaluates the printed text of every scalar function of the engine, of the
operators and of a range of CAST types against the original on the engine, so a change of sqlglot that makes a
construct unfaithful fails there.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp as sqlglot_exp
from sqlglot.dialects.sqlite import SQLite
from sqlglot.parsers.sqlite import SQLiteParser
from sqlglot import TokenType

from .sql_frontend import _matview_generate


class _Parser(SQLiteParser):
    # a call of any function is an ``Anonymous`` node: printed with its name and arguments as parsed
    FUNCTIONS = {}
    FUNCTION_PARSERS = {"CAST": lambda self: self._parse_written_cast()}

    def _parse_written_cast(self) -> sqlglot_exp.Expr:
        """``CAST(value AS type)`` with the type as it was written: every token up to the closing parenthesis (SQLite
        takes any sequence of names, with an optional size, as a type name)."""
        value = self._parse_assignment()
        if not self._match(TokenType.ALIAS):
            self.raise_error("Expected AS after CAST")
        start, depth = self._index, 0
        while self._curr is not None and (depth > 0 or self._curr.token_type != TokenType.R_PAREN):
            depth += {TokenType.L_PAREN: 1, TokenType.R_PAREN: -1}.get(self._curr.token_type, 0)
            self._advance()
        taken = self._tokens[start : self._index]
        if not taken:
            self.raise_error("Expected a type after CAST(... AS")
        text = " ".join(
            '"' + token.text.replace('"', '""') + '"' if token.token_type == TokenType.IDENTIFIER else token.text
            for token in taken
        )
        return self.expression(
            sqlglot_exp.Cast(this=value, to=sqlglot_exp.DataType(this=sqlglot_exp.DType.USERDEFINED, kind=text))
        )


class SQLiteExpressions(SQLite):
    """SQLite as sqlglot reads it, except that function calls and CAST types are kept as written."""

    Parser = _Parser


def parse_expression(sql: str) -> sqlglot_exp.Expr:
    """The expression ``sql`` (any SQLite expression) as a syntax tree that prints back as written."""
    return sqlglot.parse_one(f"SELECT {sql}", read=SQLiteExpressions).expressions[0]


def print_expression(node: sqlglot_exp.Expr) -> str:
    """SQLite text of a node of ``parse_expression``'s trees (or of nodes built from them)."""
    return _matview_generate(node, "sqlite")

