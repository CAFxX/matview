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

from typing import Dict, List, Optional, Tuple, Type

import sqlglot
from sqlglot import exp as sqlglot_exp
from sqlglot.dialects.sqlite import SQLite
from sqlglot.parsers.sqlite import SQLiteParser
from sqlglot import TokenType

from .sql_frontend import _matview_generate

_WRITTEN = "written"  # meta of a parenthesis of the text
_SYNTHESIZED = "synthesized"  # meta of a parenthesis sqlglot added
POSTFIX_NOT = "postfix_not"  # meta of the Not that is the ``NOT`` of ``x NOT IN`` (``NOT x IN`` has the same tree)


class _Parser(SQLiteParser):
    # a call of any function is an ``Anonymous`` node: printed with its name and arguments as parsed
    FUNCTIONS = {}
    FUNCTION_PARSERS = {"CAST": lambda self: self._parse_written_cast()}
    # ``j -> 'a.b'``: sqlglot turns the right operand of a JSON arrow into a JSON path (``'$.a.b'``), which SQLite reads as
    # another key: the operand stays the expression that was written, whatever it is (a key, a path, a column, a number)
    COLUMN_OPERATORS = {
        **SQLiteParser.COLUMN_OPERATORS,
        TokenType.ARROW: lambda self, this, operand: self.expression(sqlglot_exp.JSONExtract(this=this, expression=operand)),
        TokenType.DARROW: lambda self, this, operand: self.expression(
            sqlglot_exp.JSONExtractScalar(this=this, expression=operand)
        ),
    }

    def _parse_paren(self) -> Optional[sqlglot_exp.Expr]:
        """A parenthesis of the text (sqlglot also adds ones of its own where it groups otherwise than the text does)."""
        parsed = super()._parse_paren()
        if isinstance(parsed, sqlglot_exp.Paren):
            parsed.meta[_WRITTEN] = True
        return parsed

    def _negate_range(self, this: Optional[sqlglot_exp.Expr] = None) -> Optional[sqlglot_exp.Expr]:
        """``x NOT IN (...)`` (and ``NOT BETWEEN``, ``NOT GLOB`` ...): sqlglot reads the NOT that follows the operand as a NOT
        in front of the predicate, which is the tree of ``NOT x IN (...)`` too. SQLite reads them differently (the first is
        the operator ``NOT IN``, the second the operator ``NOT`` applied to the result), so the first is marked."""
        negated = super()._negate_range(this)
        if isinstance(negated, sqlglot_exp.Not):
            negated.meta[POSTFIX_NOT] = True
        return negated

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
    """The expression ``sql`` (any SQLite expression) as a syntax tree that prints back as written. A parenthesis that is
    not the text's, which sqlglot adds where it groups operators as it ranks them, is marked ``synthesized``: it says how
    sqlglot read the text, not how SQLite does."""
    tree = sqlglot.parse_one(f"SELECT {sql}", read=SQLiteExpressions).expressions[0]
    for paren in tree.find_all(sqlglot_exp.Paren):
        if not paren.meta.get(_WRITTEN):
            paren.meta[_SYNTHESIZED] = True
    return tree


def print_expression(node: sqlglot_exp.Expr) -> str:
    """SQLite text of a node of ``parse_expression``'s trees (or of nodes built from them), with the parentheses that make
    SQLite group the operators as the tree does (``enclose_by_sqlite_precedence``): a tree built by moving an operand under
    another operator (``CASE NOT x WHEN v`` into ``NOT x = v``) prints as it reads, and text printed in the middle of a
    rewrite and parsed again is the same expression."""
    enclosed = node.copy()
    enclose_by_sqlite_precedence(enclosed)
    # sqlglot prints the operator ``NOT IN`` as the operator ``NOT`` in front of ``IN``, which differs where the right
    # operand of IS is ``x NOT IN ()`` (a test of truth) and ``NOT x IN ()`` (a comparison): the first is printed as written
    for negated in sorted(_empty_not_in(enclosed), key=lambda n: -n.depth):
        spelled = f"{_matview_generate(negated.this.this, 'sqlite')} NOT IN ()"
        replacement = sqlglot_exp.Var(this=spelled)
        if negated is enclosed:
            return spelled
        negated.replace(replacement)
    # sqlglot prints ``~ ~b`` as ``~~b``, which its tokenizer reads as the operator LIKE of PostgreSQL: the inner one is
    # written in parentheses (the same expression for SQLite)
    for inner in [n for n in enclosed.find_all(sqlglot_exp.BitwiseNot) if isinstance(n.this, sqlglot_exp.BitwiseNot)]:
        inner.set("this", sqlglot_exp.Paren(this=inner.this))
    return _matview_generate(enclosed, "sqlite")


def _empty_not_in(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    """The ``x NOT IN ()`` of ``node`` (the tree of the written ``NOT`` of the operator, not of the operator ``NOT``)."""
    return [
        n
        for n in node.find_all(sqlglot_exp.Not)
        if n.meta.get(POSTFIX_NOT)
        and isinstance(n.this, sqlglot_exp.In)
        and not n.this.args.get("expressions")
        and all(n.this.args.get(k) is None for k in ("query", "unnest", "field"))
    ]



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


# what ``x NOT <predicate>`` is in sqlglot's tree: the NOT of the text follows its operand, and is parsed in front of it
_NEGATED_POSTFIX = (
    sqlglot_exp.In, sqlglot_exp.Between, sqlglot_exp.Like, sqlglot_exp.Glob, sqlglot_exp.RegexpLike, sqlglot_exp.Match,
    sqlglot_exp.Is, sqlglot_exp.Escape,
)


def _synthesized(node: sqlglot_exp.Expr) -> bool:
    return isinstance(node, sqlglot_exp.Paren) and bool(node.meta.get(_SYNTHESIZED))


def _read_level(node: sqlglot_exp.Expr) -> int:
    """The level ``node`` has for the operator it is an operand of: a parenthesis sqlglot added encloses nothing (it is
    what sqlglot's own ranking needed), so the operand is what it encloses; a NOT sqlglot put in front of its operand and
    enclosed is the postfix ``NOT IN``, ``NOT BETWEEN``, ``NOT LIKE`` ... of the text, which has their level."""
    inner = node
    while _synthesized(inner):
        inner = inner.this
    if inner is not node and isinstance(inner, sqlglot_exp.Not) and isinstance(inner.this, _NEGATED_POSTFIX):
        return SQLITE_PRECEDENCE["IN"]
    return _level(inner)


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


def _is_prefix_not(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` is the operator ``NOT`` (not the ``NOT`` of ``x NOT IN``), possibly in a parenthesis sqlglot added
    (``g IS NOT NOT x`` is ``g IS NOT (NOT x)`` for both)."""
    while _synthesized(node):
        node = node.this
    return isinstance(node, sqlglot_exp.Not) and not node.meta.get(POSTFIX_NOT)


def _misgrouped(node: sqlglot_exp.Expr) -> List[Tuple[sqlglot_exp.Expr, sqlglot_exp.Expr]]:
    """``(operator, operand)`` of every operand of the tree that SQLite would not group into its operator when printed
    without parentheses: an operand of an operator of level L binds at least as tight as L (tighter for the right one, as
    operators of one level group to the left). The operand of an operator written after its operand, ``NOT`` of
    ``x NOT IN (...)``, has moved in front of it in the tree; it is then checked where it stands."""
    found = []
    for operator in node.find_all(sqlglot_exp.Expr):
        if _synthesized(operator):
            continue  # what it encloses is checked as the operand it is of the operator outside
        level = _level(operator)
        if level == _ATOM:
            continue
        for operand, is_right in _operands(operator):
            if operand is None:
                continue
            if is_right and isinstance(operator, sqlglot_exp.Binary) and _is_prefix_not(operand):
                continue  # ``f = NOT d``: the NOT takes what binds tighter to its right, in sqlglot's tree and in SQLite's
            inner = _read_level(operand)
            if inner < level or (is_right and inner == level):
                found.append((operator, operand))
    return found


# words of SQLite that are operators or delimiters of an expression and cannot be a name unquoted: sqlglot reads one that
# follows an operand it cannot place as a name (``x BETWEEN a IS -1 AND c``: ``IS - 1``), which no tree can undo
_OPERATOR_WORDS = frozenset(
    ("AND", "OR", "NOT", "IS", "IN", "BETWEEN", "LIKE", "GLOB", "REGEXP", "MATCH", "ISNULL", "NOTNULL", "ESCAPE", "COLLATE", "DISTINCT",
     "FROM", "CASE", "WHEN", "THEN", "ELSE", "END", "AS", "NULL", "TRUE", "FALSE")
)


def require_sqlite_grouping(node: sqlglot_exp.Expr) -> None:
    """Raises ``UnfaithfulReading`` unless the tree of an expression parsed by ``parse_expression`` is the one SQLite reads
    from the same sequence of operators and operands: sqlglot's own ranking of ``=``, ``IN``, ``BETWEEN``, ``LIKE`` and
    ``<`` is not (``a = x BETWEEN 0 AND 9``), and no operand of any operator may group into it otherwise
    (``_misgrouped``)."""
    for name in node.find_all(sqlglot_exp.Identifier):
        if not name.args.get("quoted") and name.name.upper() in _OPERATOR_WORDS:
            raise UnfaithfulReading(f"sqlglot reads the operator {name.name!r} as a name: it cannot place it")
    for operator, operand in _misgrouped(node)[:1]:
        raise UnfaithfulReading(
            f"sqlglot reads {print_expression(operand)!r} as an operand of {print_expression(operator)!r}, SQLite "
            f"groups it the other way"
        )


def enclose_by_sqlite_precedence(node: sqlglot_exp.Expr) -> None:
    """Wraps in parentheses, in place, every operand of the tree that SQLite would group otherwise when it is printed
    (``_misgrouped``): a tree that has been built by moving an operand into a new operator (``CASE NOT x WHEN v`` into
    ``NOT x = v``, which SQLite reads as ``NOT (x = v)``) prints as the tree says. Innermost first, so that each
    operand is wrapped with its own wrapping done."""
    for _, operand in reversed(_misgrouped(node)):
        operand.replace(sqlglot_exp.Paren(this=operand.copy()))
