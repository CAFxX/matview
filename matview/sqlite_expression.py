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

It does not keep how sqlglot groups the operators of an expression written without parentheses: sqlglot ranks them
differently from SQLite (``a = x BETWEEN 0 AND 9`` is ``(a = x) BETWEEN 0 AND 9`` in SQLite, ``a = (x BETWEEN 0 AND 9)``
in sqlglot), so a tree whose operands are edited would be edited at the wrong place. ``require_sqlite_grouping`` checks
that the tree groups as SQLite does and raises ``UnfaithfulReading`` where it does not (the caller refuses the view).

``test_sqlite_expression_fidelity`` evaluates the printed text of every scalar function of the engine, of the
operators and of a range of CAST types against the original on the engine, so a change of sqlglot that makes a
construct unfaithful fails there.
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple, Type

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



class UnfaithfulReading(ValueError):
    """sqlglot reads an expression otherwise than SQLite does (it does not parse it, or it groups its operators
    differently), so that editing the tree would not edit the expression the engine evaluates."""


# SQLite's operator precedence, loosest first (parse.y of the SQLite source, https://sqlite.org/lang_expr.html#operators).
# Every binary operator is left associative; NOT and the unary operators are prefix operators. The table is data about
# the engine, checked against it for every pair of operators by test_sqlite_expression_fidelity.PrecedenceTableTests.
SQLITE_PRECEDENCE: Dict[str, int] = {
    "OR": 1,
    "AND": 2,
    "NOT": 3,
    **dict.fromkeys(
        (
            "=", "==", "<>", "!=", "IS", "IS NOT", "IS DISTINCT FROM", "IS NOT DISTINCT FROM", "LIKE", "NOT LIKE", "GLOB",
            "NOT GLOB", "REGEXP", "NOT REGEXP", "MATCH", "NOT MATCH", "IN", "NOT IN", "BETWEEN", "NOT BETWEEN", "ISNULL",
            "NOTNULL", "NOT NULL",
        ),
        4,
    ),
    **dict.fromkeys(("<", "<=", ">", ">="), 5),
    **dict.fromkeys(("&", "|", "<<", ">>"), 7),
    **dict.fromkeys(("+", "-"), 8),
    **dict.fromkeys(("*", "/", "%"), 9),
    **dict.fromkeys(("||", "->", "->>"), 10),
    "COLLATE": 11,
    "~": 12,
}
_ATOM = 100  # parentheses, calls, columns, literals, CASE, CAST, subqueries: nothing outside them groups with the inside
# The operator of SQLite that each sqlglot node class stands for (the spelling is any of the table's for its level).
_OPERATOR: Dict[Type[sqlglot_exp.Expr], str] = {
    sqlglot_exp.Or: "OR", sqlglot_exp.And: "AND", sqlglot_exp.Not: "NOT",
    sqlglot_exp.EQ: "=", sqlglot_exp.NEQ: "<>", sqlglot_exp.NullSafeEQ: "IS", sqlglot_exp.NullSafeNEQ: "IS NOT",
    sqlglot_exp.Is: "IS", sqlglot_exp.In: "IN", sqlglot_exp.Between: "BETWEEN", sqlglot_exp.Like: "LIKE",
    sqlglot_exp.Glob: "GLOB", sqlglot_exp.RegexpLike: "REGEXP", sqlglot_exp.Match: "MATCH", sqlglot_exp.Escape: "LIKE",
    sqlglot_exp.LT: "<", sqlglot_exp.LTE: "<=", sqlglot_exp.GT: ">", sqlglot_exp.GTE: ">=",
    sqlglot_exp.BitwiseAnd: "&", sqlglot_exp.BitwiseOr: "|", sqlglot_exp.BitwiseLeftShift: "<<",
    sqlglot_exp.BitwiseRightShift: ">>", sqlglot_exp.Add: "+", sqlglot_exp.Sub: "-", sqlglot_exp.Mul: "*",
    sqlglot_exp.Div: "/", sqlglot_exp.Mod: "%", sqlglot_exp.DPipe: "||", sqlglot_exp.JSONExtract: "->",
    sqlglot_exp.JSONExtractScalar: "->>", sqlglot_exp.Collate: "COLLATE", sqlglot_exp.Neg: "~", sqlglot_exp.Pos: "~",
    sqlglot_exp.BitwiseNot: "~",
}
# operator-like nodes that enclose their operands (a column's qualifier, EXISTS (...)): no operator groups into them
_ENCLOSED = (sqlglot_exp.Paren, sqlglot_exp.Dot, sqlglot_exp.Exists, sqlglot_exp.SubqueryPredicate)
_PREFIX = (sqlglot_exp.Not, sqlglot_exp.Neg, sqlglot_exp.Pos, sqlglot_exp.BitwiseNot)


def _level(node: sqlglot_exp.Expr) -> int:
    """The precedence level of the operator ``node`` is, or ``_ATOM``. A node that is an operator for sqlglot and is not
    in the table cannot be placed: ``UnfaithfulReading``."""
    if isinstance(node, _ENCLOSED):
        return _ATOM
    spelling = _OPERATOR.get(type(node))
    if spelling is not None:
        return SQLITE_PRECEDENCE[spelling]
    if isinstance(node, (sqlglot_exp.Binary, sqlglot_exp.Unary, sqlglot_exp.Predicate)):
        raise UnfaithfulReading(f"an operator that is not known: {type(node).__name__}")
    return _ATOM


def _operands(node: sqlglot_exp.Expr) -> Tuple[Tuple[Optional[sqlglot_exp.Expr], bool], ...]:
    """The operands of an operator that its text does not enclose, each with whether SQLite reads it as the right
    operand (which must bind tighter than the operator: operators of one level group to the left)."""
    if isinstance(node, _PREFIX):
        return ((node.this, False),)  # the operand of a prefix operator is one that binds at least as tight
    if isinstance(node, sqlglot_exp.Collate):
        return ((node.this, False),)
    if isinstance(node, sqlglot_exp.In):
        return ((node.this, False),)  # the list and the query are enclosed
    if isinstance(node, sqlglot_exp.Between):
        return ((node.this, False), (node.args.get("low"), True), (node.args.get("high"), True))
    return ((node.this, False), (node.args.get("expression"), True))


def require_sqlite_grouping(node: sqlglot_exp.Expr) -> None:
    """Raises ``UnfaithfulReading`` unless every operator of the tree has, as operands that its text does not enclose,
    only operators that SQLite groups into it: an operand of an operator of level L binds at least as tight as L (tighter
    for the right one, as operators of one level group to the left). The tree of an expression that satisfies this at
    every operator is the one SQLite reads from the same sequence of operators and operands; sqlglot's own
    ranking of ``=``, ``IN``, ``BETWEEN``, ``LIKE`` and ``<`` is not (``a = x BETWEEN 0 AND 9``). The operand of an
    operator written after its operand, ``NOT`` of ``x NOT IN (...)``, has moved in front of it in the tree; it is then
    checked where it stands."""
    for operator in node.find_all(sqlglot_exp.Expr):
        level = _level(operator)
        if level == _ATOM:
            continue
        for operand, is_right in _operands(operator):
            if operand is None:
                continue
            inner = _level(operand)
            if inner < level or (is_right and inner == level):
                raise UnfaithfulReading(
                    f"sqlglot reads {print_expression(operand)!r} as an operand of {print_expression(operator)!r}, SQLite "
                    f"groups it the other way"
                )
