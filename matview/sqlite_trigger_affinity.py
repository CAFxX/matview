"""Comparisons of a value that is not the column it stands for, evaluated as that column's are.

A comparison converts its operands by the affinity of the *columns* in it (https://sqlite.org/datatype3.html, section
4.2). Two things in generated SQL stand for a column of the original view and have another affinity than it:

* a trigger's ``NEW.g``, which has none (measured, SQLite 3.46 and 3.54: ``NEW.g = 5`` is false for a TEXT column
  ``g`` holding '5', where ``g = 5`` is true);
* a stored column of the materialized view, which has the affinity of its declared type, where the aggregate or
  expression it holds has none (``HAVING COUNT(*) > '1'`` is false, ``n > '1'`` on an INTEGER column ``n`` is true).

A predicate or an expression evaluated on either would select other rows than the original view's.
``exact_comparisons`` rewrites such a comparison so that it does what the original's does, whatever the other
operand, by spelling the two conversions of the rules as expressions:

* NUMERIC applied to an operand (the other operand has INTEGER, REAL or NUMERIC affinity, this one TEXT, BLOB or none)
  is ``CASE WHEN typeof(x) = 'text' AND CAST(x AS NUMERIC) = x THEN CAST(x AS NUMERIC) ELSE x END``: the CAST has the
  NUMERIC affinity, so the equality converts ``x`` exactly as the rule does and holds only for a well formed number.
* TEXT applied to an operand (this column is TEXT and the other operand has no affinity) is
  ``CASE WHEN typeof(x) IN ('integer', 'real') THEN CAST(x AS TEXT) ELSE x END``.

Both operands are then read without affinity (a column or a CAST in the comparison is read behind unary plus), so the
engine converts nothing of its own. A column keeps its collation behind a unary plus and a CASE has none, so where a
collation other than BINARY decides the original comparison the conversion is distributed over the comparison
(``CASE WHEN c THEN a = y ELSE x = y END``), which compares the column by the engine's own rules; a COLLATE of the
rewrite's own would be seen by every expression around the comparison, which the original comparison is not. An operand whose affinity is not known without running the query (a subquery) is
refused: the caller reports it.
"""

from __future__ import annotations

from typing import Callable, List, NamedTuple, Optional, Tuple

from sqlglot import errors as sqlglot_errors, exp as sqlglot_exp

from .sql_frontend import _sqlite_type_affinity
from .sqlite_expression import (
    POSTFIX_NOT,
    UnfaithfulReading,
    parse_expression,
    print_expression,
    require_sqlite_grouping,
)

_NUMERIC = frozenset({"INTEGER", "REAL", "NUMERIC"})
_KNOWN = _NUMERIC | {"NONE", "BLOB", "TEXT"}
# The conversion of an operand repeats it (five times), and a comparison that is an operand of another is repeated
# with it: nested comparisons grow five-fold per level. An operand that a rewrite repeats is bounded: three nested
# comparisons (the operand of the third has 270 nodes, the rewrite of the three 1,400 nodes, 5 kB of SQL) are within
# it, four are not. What a rewrite adds is then at most five times the bound for each comparison, whatever is nested.
_MAX_REPEATED_OPERAND = 400
_COMPARISONS = (
    sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE,
    sqlglot_exp.NullSafeEQ, sqlglot_exp.NullSafeNEQ,
)


class AffinityUnresolved(Exception):
    """An operand of a comparison with a trigger row has an affinity that is not known without running the query.
    ``remedy`` is the text of the equivalent written out where there is one that registers (the general remedy of the
    refusal otherwise)."""

    def __init__(self, text: str, remedy: Optional[str] = None) -> None:
        super().__init__(text)
        self.remedy = remedy


class EmptyListTest(AffinityUnresolved):
    """``x IS (y NOT IN ())`` with a ``y`` that holds, or may hold, a function call: SQLite 3.54 does not read the empty
    list as the constant it is for 3.46 (a test of truth: ``x IS TRUE``) but evaluates ``y`` and compares ``x`` with the
    result. ``remedy`` is the test of truth written out."""


class ExpressionTooLarge(AffinityUnresolved):
    """An operand that the rewrite of a comparison repeats has more than ``_MAX_REPEATED_OPERAND`` nodes."""


class CarriedColumn(NamedTuple):
    """What ``carried`` says of a column that stands for a column of the original view: the affinity and the
    collation the original's column has, and the affinity the column it is read as has (none for a trigger row, whose
    ``NEW.g`` keeps the collation of ``g``). ``collation`` is None for a value that is not a column (an aggregate): it
    defers to the other operand's, where a column's own (``BINARY`` by default) does not."""

    original: str
    actual: str
    collation: Optional[str] = "BINARY"


class Converted(NamedTuple):
    """The operands of a comparison once the conversions of the rules are spelled out: ``converted`` is the position
    (0 or 1) of the operand that is a ``CASE`` of a conversion, the other is read without an affinity."""

    left: sqlglot_exp.Expr
    right: sqlglot_exp.Expr
    converted: int


Carried = Callable[[sqlglot_exp.Column], Optional[CarriedColumn]]


# What an expression that holds no function call is made of (SQLite 3.54 keeps the operand of an empty IN list that has one,
# as it would a side effect, and reads the list as a value). LIKE, GLOB, REGEXP, MATCH and the JSON arrows are calls of
# functions for the parser (measured on 3.54.1, test_sqlite_trigger_affinity.EmptyListTests), and so is every function.
_CALL_FREE = (
    sqlglot_exp.Column, sqlglot_exp.Identifier, sqlglot_exp.Literal, sqlglot_exp.Null, sqlglot_exp.Boolean,
    sqlglot_exp.Paren, sqlglot_exp.Tuple, sqlglot_exp.Placeholder, sqlglot_exp.Parameter, sqlglot_exp.DataType,
    sqlglot_exp.Cast, sqlglot_exp.Case, sqlglot_exp.If, sqlglot_exp.Collate, sqlglot_exp.Neg, sqlglot_exp.Pos,
    sqlglot_exp.BitwiseNot, sqlglot_exp.Not, sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.EQ, sqlglot_exp.NEQ,
    sqlglot_exp.LT, sqlglot_exp.LTE, sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.NullSafeEQ, sqlglot_exp.NullSafeNEQ,
    sqlglot_exp.Is, sqlglot_exp.In, sqlglot_exp.Between, sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul,
    sqlglot_exp.Div, sqlglot_exp.Mod, sqlglot_exp.DPipe, sqlglot_exp.BitwiseAnd, sqlglot_exp.BitwiseOr,
    sqlglot_exp.BitwiseLeftShift, sqlglot_exp.BitwiseRightShift,
)


def _element(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
    """An element of a row value as the operand of a scalar comparison. ``TRUE`` and ``FALSE`` are the numbers 1 and 0
    there, but SQLite reads ``x IS [NOT] TRUE`` (parenthesized or not) as the boolean test, which is not the comparison
    ``x IS [NOT] 1`` that the row value makes of its element."""
    inner = node
    while isinstance(inner, sqlglot_exp.Paren):
        inner = inner.this
    if isinstance(inner, sqlglot_exp.Boolean):
        return sqlglot_exp.Literal.number(1 if inner.this else 0)
    return node


def exact_comparisons(expr: str, carried: Carried, condition: bool = False, row_name: Optional[str] = None) -> str:
    """``expr`` with every comparison that has a carried column as an operand rewritten to compare as the original
    view's column does. ``carried(column)`` is ``(original affinity, actual affinity)`` of a column that stands for
    another, None for any other column. ``condition`` says that only whether ``expr`` is true is used (a join or a
    WHERE condition), which allows a comparison that decides it (not under NOT) to be written where an index serves it.
    ``row_name`` is the name under which the user wrote the table of a trigger row (``NEW``, ``OLD``) in a view of
    several tables, which a refusal and its remedy are written with (None: the columns are not qualified). Raises ``AffinityUnresolved``."""
    try:
        item = parse_expression(expr)
    except sqlglot_errors.ParseError as exc:
        raise UnfaithfulReading(f"sqlglot does not parse {expr!r}: {str(exc).splitlines()[0]}") from exc
    if not any(carried(n) is not None for n in item.find_all(sqlglot_exp.Column)):
        return expr
    require_sqlite_grouping(item)
    wrapper = sqlglot_exp.Paren(this=item)  # the root has a parent, so that it can be replaced like any other node
    walker = _Rewriter(carried, condition, row_name)
    for node in reversed(list(wrapper.find_all(*_COMPARISONS, sqlglot_exp.In, sqlglot_exp.Between, sqlglot_exp.Case))):
        walker.rewrite(node)
    if not walker.changed:
        return expr
    return print_expression(wrapper.this)


def _repeated(*operands: sqlglot_exp.Expr) -> None:
    """Raises ``ExpressionTooLarge`` if an operand that is about to be repeated is larger than the bound."""
    for operand in operands:
        if sum(1 for _ in operand.walk()) > _MAX_REPEATED_OPERAND:
            raise ExpressionTooLarge(print_expression(operand))


def _joined(connective: type, operands: List[sqlglot_exp.Expr]) -> sqlglot_exp.Expr:
    """``operands`` joined left to right by ``connective`` (``And`` or ``Or``)."""
    joined = operands[0]
    for operand in operands[1:]:
        joined = connective(this=joined, expression=operand)
    return joined


class _Rewriter:
    def __init__(self, carried: Carried, condition: bool = False, row_name: Optional[str] = None) -> None:
        self.carried = carried
        self.condition = condition
        self.row_name = row_name
        self.changed = False

    def _shown(self, node: sqlglot_exp.Expr) -> str:
        """``node`` as the user is shown it (in a refusal and in its remedy): the trigger row (``NEW``, ``OLD``) is the
        table that the user wrote, under the name ``row_name`` (none: unqualified, as a view of one table is written),
        so that the text is as unambiguous in the view as the user's own."""
        shown = node.copy()
        for column in shown.find_all(sqlglot_exp.Column):
            if column.table.upper() in ("NEW", "OLD"):
                column.set("table", None if self.row_name is None else sqlglot_exp.to_identifier(self.row_name))
        return print_expression(shown)

    # -- affinity of an operand ------------------------------------------------------------------

    @staticmethod
    def _peel(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """``node`` without the parentheses and collation around it, neither of which changes its affinity. No function
        keeps the affinity or the collation of its argument (``likely(g) = 5`` is false for a TEXT ``g`` holding '5'
        and ``likely(nc) = 'abc'`` for a NOCASE ``nc`` holding 'ABC': measured on every scalar function of 3.46 and
        3.54, test_sqlite_trigger_affinity.EngineFactTests)."""
        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Collate)):
            node = node.this
        return node

    def _is_carried(self, node: sqlglot_exp.Expr) -> bool:
        node = self._peel(node)
        return isinstance(node, sqlglot_exp.Column) and self.carried(node) is not None

    def _affinities(self, node: sqlglot_exp.Expr) -> Tuple[str, str]:
        """``(original, actual)``: the affinity the operand ``node`` has in the original view (that of its column or
        CAST, none for any other expression) and the one SQLite gives it in the SQL that evaluates it."""
        node = self._peel(node)
        if isinstance(node, sqlglot_exp.Column):
            found = self.carried(node)
            if found is None:
                raise AffinityUnresolved(self._shown(node))
            return found.original, found.actual
        if isinstance(node, sqlglot_exp.Cast) and not isinstance(node, sqlglot_exp.TryCast):
            target = node.args.get("to")
            declared = _sqlite_type_affinity(target.sql(dialect="sqlite")) if target is not None else "NONE"
            return declared, declared
        if isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Select, sqlglot_exp.Exists, sqlglot_exp.Window)):
            raise AffinityUnresolved(self._shown(node))
        return "NONE", "NONE"

    def affinity(self, node: sqlglot_exp.Expr) -> str:
        return self._affinities(node)[0]

    # -- collation of an operand -------------------------------------------------------------------

    def _collation(self, node: sqlglot_exp.Expr) -> Tuple[Optional[str], bool]:
        """``(collation, explicit)`` the operand ``node`` brings to a comparison in the original view
        (``sqlite3ExprCollSeq``): that of a COLLATE operator (explicit), else that of the column it is, seen through
        parentheses, a unary plus and a CAST; None for any other expression. An explicit COLLATE deeper in an
        expression is not resolved: ``AffinityUnresolved``."""
        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Pos)) or (
            isinstance(node, sqlglot_exp.Cast) and not isinstance(node, sqlglot_exp.TryCast)
        ):
            node = node.this
        if isinstance(node, sqlglot_exp.Collate):
            return node.expression.name.upper(), True
        if isinstance(node, sqlglot_exp.Column):
            found = self.carried(node)
            if found is None:
                raise AffinityUnresolved(self._shown(node))
            return found.collation, False
        if isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
            return None, False
        scope = node.find_ancestor(sqlglot_exp.Select)
        if any(c.find_ancestor(sqlglot_exp.Select) is scope for c in node.find_all(sqlglot_exp.Collate)):
            raise AffinityUnresolved(self._shown(node))
        return None, False

    # -- the conversions ---------------------------------------------------------------------------

    @staticmethod
    def _sql(node: sqlglot_exp.Expr) -> str:
        return print_expression(node)

    def _bare(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """``node`` read without an affinity of its own."""
        if self._affinities(node)[1] == "NONE":
            return node.copy()
        return sqlglot_exp.Pos(this=sqlglot_exp.Paren(this=node.copy()))

    @classmethod
    def _is_number_or_null(cls, node: sqlglot_exp.Expr) -> bool:
        if isinstance(node, (sqlglot_exp.Neg, sqlglot_exp.Pos)):
            return cls._is_number_or_null(node.this)
        return isinstance(node, sqlglot_exp.Null) or (isinstance(node, sqlglot_exp.Literal) and not node.is_string)

    @staticmethod
    def _is_string_or_null(node: sqlglot_exp.Expr) -> bool:
        return isinstance(node, sqlglot_exp.Null) or (isinstance(node, sqlglot_exp.Literal) and node.is_string)

    @staticmethod
    def _plain_integer(text: str) -> bool:
        """Whether ``text`` is an integer as SQLite writes it, small enough for any engine to store exactly."""
        return text.lstrip("-").isascii() and text.lstrip("-").isdigit() and str(int(text)) == text and abs(int(text)) < 2**53

    @staticmethod
    def _in_place_of_core(node: sqlglot_exp.Expr, replacement: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """``replacement`` where ``node`` has its core, inside the parentheses and the COLLATE around it: the explicit
        collation of an operand decides the comparison, whatever the operand has become."""
        wrapped = node.copy()
        holder, core = None, wrapped
        while isinstance(core, (sqlglot_exp.Paren, sqlglot_exp.Collate)):
            holder, core = core, core.this
        if holder is None:
            return replacement
        holder.set("this", replacement)
        return wrapped

    def _numeric(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        peeled = self._peel(node)
        if self._is_number_or_null(peeled):
            return node.copy()  # a number or NULL is what NUMERIC affinity would make of it
        if isinstance(peeled, sqlglot_exp.Literal) and peeled.is_string:
            if self._plain_integer(peeled.name):
                # '5' is the number 5 under NUMERIC affinity
                return self._in_place_of_core(node, sqlglot_exp.Literal.number(peeled.name))
            if peeled.name.isascii() and peeled.name.isalpha():
                return node.copy()  # a word is not a number: NUMERIC affinity leaves it as text
        _repeated(node)
        x = self._sql(self._bare(node))
        return parse_expression(
            f"CASE WHEN typeof({x}) = 'text' AND CAST({x} AS NUMERIC) = {x} THEN CAST({x} AS NUMERIC) ELSE {x} END"
        )

    def _text(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        peeled = self._peel(node)
        if self._is_string_or_null(peeled):
            return node.copy()  # a string or NULL is what TEXT affinity would make of it
        negative = isinstance(peeled, sqlglot_exp.Neg) and peeled.this.name != "0"
        digits = peeled.this if negative else peeled
        if isinstance(digits, sqlglot_exp.Literal) and not digits.is_string and self._plain_integer(digits.name):
            # the text of the integer 5 is '5'
            return self._in_place_of_core(node, sqlglot_exp.Literal.string(("-" if negative else "") + digits.name))
        _repeated(node)
        x = self._sql(self._bare(node))
        return parse_expression(f"CASE WHEN typeof({x}) IN ('integer', 'real') THEN CAST({x} AS TEXT) ELSE {x} END")

    def _converted(
        self, left: sqlglot_exp.Expr, right: sqlglot_exp.Expr, left_aff: str, right_aff: str
    ) -> Optional[Converted]:
        """The two operands of a comparison of operands with these affinities, converted as the rules say, or None
        when the rules convert nothing."""
        left_numeric, right_numeric = left_aff in _NUMERIC, right_aff in _NUMERIC
        if left_numeric and not right_numeric:
            return Converted(self._bare(left), self._numeric(right), 1)
        if right_numeric and not left_numeric:
            return Converted(self._numeric(left), self._bare(right), 0)
        if not left_numeric and not right_numeric:
            if left_aff == "TEXT" and right_aff == "NONE":
                return Converted(self._bare(left), self._text(right), 1)
            if right_aff == "TEXT" and left_aff == "NONE":
                return Converted(self._text(left), self._bare(right), 0)
        return None

    def _replace(self, operand: sqlglot_exp.Expr, carried: sqlglot_exp.Expr) -> None:
        """Replace ``operand`` (a carried column, possibly in parentheses) by what ``_as_original`` makes of it."""
        replacement = self._as_original(carried)
        if replacement is not carried:
            operand.replace(replacement)
            self.changed = True

    def _as_original(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """``node``, a carried column, read so that the engine compares it with an operand of an affinity it does not know
        as the original does: as it is when it has its original affinity, without one when the original has none."""
        original, actual = self._affinities(node)
        if original == actual:
            return node
        if original == "NONE":
            return self._bare(node)
        raise AffinityUnresolved(self._shown(node))

    @staticmethod
    def _applied(left: str, right: str) -> str:
        """The affinity SQLite applies to both operands of a comparison of operands with these affinities
        (``sqlite3CompareAffinity``): NUMERIC when both have one and one is numeric, or when only one has an affinity
        and it is numeric; TEXT when the only one is TEXT; else NONE (no conversion)."""
        if left != "NONE" and right != "NONE":
            return "NUMERIC" if left in _NUMERIC or right in _NUMERIC else "NONE"
        column = right if left == "NONE" else left
        if column in _NUMERIC:
            return "NUMERIC"
        return "TEXT" if column == "TEXT" else "NONE"

    def _held(self, node: sqlglot_exp.Expr, own: str) -> str:
        """The class of value the operand ``node`` (of original affinity ``own``) is known to hold already: a numeric
        literal is a number, a string literal text, NULL nothing a conversion changes; a column holds what its
        affinity makes of what it was given."""
        node = self._peel(node)
        if isinstance(node, sqlglot_exp.Null):
            return "ANY"
        if self._is_number_or_null(node):
            return "NUMERIC"
        if isinstance(node, sqlglot_exp.Literal):
            return "TEXT"
        results = self._results_of(node)
        if results is not None:
            return self._held_by_results(results)
        return "NUMERIC" if own in _NUMERIC else own

    @staticmethod
    def _results_of(node: sqlglot_exp.Expr) -> Optional[List[sqlglot_exp.Expr]]:
        """The operands that ``node`` passes on as its value, as they are, where it is a ``CASE``, ``IIF`` or one of the
        functions that pick one of their arguments (``COALESCE``, ``IFNULL``); None for any other expression."""
        null = sqlglot_exp.Null()
        if isinstance(node, sqlglot_exp.Case):
            return [branch.args["true"] for branch in node.args["ifs"]] + [node.args.get("default") or null]
        if not isinstance(node, sqlglot_exp.Anonymous):
            return None
        arguments = list(node.expressions)
        name = node.name.upper()
        if name in ("COALESCE", "IFNULL") and len(arguments) >= 2:
            return arguments
        if name == "IIF" and len(arguments) in (2, 3):
            return [*arguments[1:], *([null] if len(arguments) == 2 else [])]
        return None

    def _held_by_results(self, results: List[sqlglot_exp.Expr]) -> str:
        """The class of value that a ``COALESCE``, ``CASE`` or ``IIF`` of these results holds: the one all its results
        hold (a result is passed on as it is, without a conversion of its own: ``COALESCE(t.i, 0)`` of an INTEGER column
        holds a number or a text that is no number, as the column does), ``ANY`` where every result is NULL, and what no
        conversion may assume (``NONE``) where the results differ or one is of a class nothing is known of."""
        classes = set()
        for result in results:
            try:
                own = self._affinities(result)[0]
            except AffinityUnresolved:
                return "NONE"
            classes.add(self._held(result, own))
        classes.discard("ANY")
        if not classes:
            return "ANY"
        return classes.pop() if len(classes) == 1 else "NONE"

    def _converts_alike(
        self,
        left: sqlglot_exp.Expr,
        right: sqlglot_exp.Expr,
        pairs: Tuple[Tuple[str, str], Tuple[str, str]],
        holds: Optional[Tuple[str, str]] = None,
    ) -> bool:
        """Whether the engine, reading the operands as they are (``pairs``: the ``(original, actual)`` affinities of
        each), converts each as it would in the original: a conversion to what an operand holds already changes nothing
        (a value of a numeric column is not numeric text, a value of a TEXT column is not a number). ``holds`` is the
        affinity of the column each operand's value was stored under where that is not the affinity it is compared
        with (the values of an IN list have none)."""
        if not {pairs[0][1], pairs[1][1]} <= _KNOWN:
            return False  # an actual affinity that is not known (a stored column's: the declared type of its table)
        wanted = self._applied(pairs[0][0], pairs[1][0])
        actual = self._applied(pairs[0][1], pairs[1][1])
        for node, own in zip((left, right), holds or (pairs[0][0], pairs[1][0])):
            held = self._held(node, own)
            effect = [None if kind == held or kind == "NONE" or held == "ANY" else kind for kind in (wanted, actual)]
            if effect[0] != effect[1]:
                return False
        return True

    # -- the nodes ---------------------------------------------------------------------------------

    def rewrite(self, node: sqlglot_exp.Expr) -> None:
        select = node.find_ancestor(sqlglot_exp.Select)
        if select is not None and select.parent is not None:
            # inside a subquery the columns of its own tables have affinities that this does not resolve: the engine
            # is left to compare the carried column with them, with the affinity the original has (a carried column
            # of another affinity than its original is read without one, which is the original's only where it has none)
            for column in list(node.find_all(sqlglot_exp.Column)):
                if self.carried(column) is not None and not isinstance(column.parent, (sqlglot_exp.Paren, sqlglot_exp.Pos)):
                    self._replace(column, column)
            return
        if isinstance(node, sqlglot_exp.In):
            self._in(node)
        elif isinstance(node, sqlglot_exp.Between):
            self._between(node)
        elif isinstance(node, sqlglot_exp.Case):
            self._case(node)
        else:
            self._apply(node)

    def _apply(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """``node``, a comparison, rewritten: in place, or replaced by what ``_comparison`` returns in its place (the
        result is returned, ``node`` itself where it is unchanged)."""
        rewritten = self._comparison(node)
        if rewritten is not node and node.parent is not None:
            node.replace(rewritten)
        return rewritten

    def _involves_row(self, *nodes: sqlglot_exp.Expr) -> bool:
        """Whether an operand is a carried column or a row value that has one (a comparison of it needs the rewrite)."""
        return any(self._is_carried(n) or self._is_row_value_of_carried(n) for n in nodes if n is not None)

    def _is_row_value_of_carried(self, node: sqlglot_exp.Expr) -> bool:
        node = self._peel(node)
        return isinstance(node, sqlglot_exp.Tuple) and any(self.carried(c) is not None for c in node.find_all(sqlglot_exp.Column))

    def _is_truth_test(self, node: sqlglot_exp.Expr) -> bool:
        """Whether ``node`` is ``x IS [NOT] <keyword>`` (``IS [NOT] DISTINCT FROM`` are the same operators): SQLite reads
        ``TRUE``, ``FALSE``, ``y IN ()`` and ``y NOT IN ()`` on the right, through any parentheses and COLLATE (the
        parser turns the last two into the constants 0 and 1 and reads them as the keywords), as a test of the truth of
        ``x``, which converts and compares nothing by affinity or collation (measured on every operand,
        test_sqlite_expression_fidelity TruthTestTests and TruthTestOperandTests). ``NOT (y IN ())``, ``NOT y IN ()``,
        ``+TRUE`` and every other operand is an operand of a comparison."""
        if not isinstance(node, (sqlglot_exp.NullSafeEQ, sqlglot_exp.NullSafeNEQ)):
            return False
        right, _ = self._right_of_truth_test(node)
        return isinstance(right, sqlglot_exp.Boolean) or (isinstance(right, sqlglot_exp.In) and self._is_empty_list(right))

    def _right_of_truth_test(self, node: sqlglot_exp.Expr) -> Tuple[sqlglot_exp.Expr, bool]:
        """The right operand of ``x IS <right>`` without the parentheses around it and the postfix NOT of ``y NOT IN ()``
        (which is then true: the second result says it was there)."""
        right = self._peel(node.expression)
        if isinstance(right, sqlglot_exp.Not) and right.meta.get(POSTFIX_NOT):
            return right.this, True
        return right, False

    def _require_call_free_list_operand(self, node: sqlglot_exp.Expr) -> None:
        """The empty list of ``x IS (y [NOT] IN ())`` is the constant of a test of truth only where ``y`` holds no function
        call (``EmptyListTest``): a column that stands for an expression of the original (an aggregate, a stored
        expression) may hold one and is no proof of it."""
        right, negated = self._right_of_truth_test(node)
        if not isinstance(right, sqlglot_exp.In):
            return
        operand = right.this
        holds_call = any(not isinstance(inner, _CALL_FREE) for inner in operand.walk())
        stands_for_expression = any(
            (found := self.carried(column)) is not None and found.collation is None for column in operand.find_all(sqlglot_exp.Column)
        )
        if not (holds_call or stands_for_expression):
            return
        keyword = "NOT TRUE" if isinstance(node, sqlglot_exp.NullSafeNEQ) else "TRUE"
        if not negated:  # ``y IN ()`` is false: the test is of falsehood
            keyword = keyword.replace("TRUE", "FALSE")
        raise EmptyListTest(self._shown(node), f"{self._shown(node.this)} IS {keyword}")

    @staticmethod
    def _is_empty_list(node: sqlglot_exp.In) -> bool:
        return not node.args.get("expressions") and node.args.get("query") is None and node.args.get("unnest") is None and node.args.get("field") is None

    def _comparison(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        if self._is_truth_test(node):
            self._require_call_free_list_operand(node)
            return node
        left, right = node.this, node.expression
        if isinstance(self._peel(left), sqlglot_exp.Tuple) or isinstance(self._peel(right), sqlglot_exp.Tuple):
            return self._row_comparison(node)
        if not self._involves_row(left, right):
            return node
        try:
            pairs = (self._affinities(left), self._affinities(right))
        except AffinityUnresolved:
            # an operand of an affinity only the engine knows (a subquery, a column of another table): the engine
            # is left to convert, and the carried operand must be read as the original is
            for side in ("this", "expression"):
                operand = node.args[side]
                if self._is_carried(operand):
                    self._replace(operand, operand)
            return node
        if self._converts_alike(left, right, pairs):
            return node  # the engine's own conversions are the original's
        if self._collation(left)[1] and self._collation(right)[1]:
            # the left COLLATE decides the comparison and is the collation it hands to the expression around it: the
            # right one does nothing, and would be found first in the rewritten comparison if that is a CASE on it
            right = self._without_collate(right)
        pair = self._converted(left, right, self.affinity(left), self.affinity(right))
        if pair is None and self._affinity_free(left, right):
            return node
        if pair is None:
            probe = self._text_key_probe(node, left, right)
            if probe is not None:
                self.changed = True
                return probe
            node.set("this", self._bare(left))
            node.set("expression", self._bare(right))
            self.changed = True
            return node
        # Both operands are now a CASE or a column read behind a unary plus, which keeps the collation of the column
        # (and of a COLLATE) and loses it for a CASE. The one the engine chose for the original comparison is not
        # named with a COLLATE of this rewrite's own: an explicit COLLATE is seen by every expression around the
        # comparison (sqlite3ExprCollSeq), which the original comparison is not. The conversion is instead distributed
        # over the comparison, ``CASE WHEN c THEN a ELSE x END = y`` as ``CASE WHEN c THEN a = y ELSE x = y END``,
        # whose ``x = y`` compares the operands the original compares and takes their collation by the same rules.
        collated = {self._collation(left)[0], self._collation(right)[0]} - {None, "BINARY"}  # else all are BINARY
        if collated and isinstance((pair.left, pair.right)[pair.converted], sqlglot_exp.Case):  # else a literal: it has no collation
            self.changed = True
            return self._distributed(node, pair)
        node.set("this", pair.left)
        node.set("expression", pair.right)
        self.changed = True
        return node

    def _is_decisive(self, node: sqlglot_exp.Expr) -> bool:
        """Whether only whether ``node`` is true matters to the expression: it is the whole expression or an operand of
        AND and OR (``NULL`` and false are alike there), not of NOT, IS, a comparison, a CASE or a function."""
        parent = node.parent
        while parent is not None:
            if not isinstance(parent, (sqlglot_exp.Paren, sqlglot_exp.And, sqlglot_exp.Or)):
                return False
            parent = parent.parent
        return True

    def _text_key_probe(
        self, node: sqlglot_exp.Expr, left: sqlglot_exp.Expr, right: sqlglot_exp.Expr
    ) -> Optional[sqlglot_exp.Expr]:
        """``t.g = NEW.x`` for a TEXT column ``t.g`` and a trigger row's value of a column of no affinity, in a condition:
        the original compares two columns, neither numeric, without a conversion, the engine converts the row's value
        to TEXT, so that a number (which the original does not equal to any text) matched its text. The value is not
        converted for any other class, so ``t.g = NEW.x AND typeof(NEW.x) NOT IN ('integer', 'real')`` is the original's
        comparison, and an index of ``t.g`` serves it (the same comparison behind a unary plus is a scan per write). A
        number is no text of a TEXT column, and a comparison that is false or NULL is not true: the conjunction is
        equal wherever only whether it is true is used (``_is_decisive``). None where the operands are anything else."""
        if not (self.condition and isinstance(node, sqlglot_exp.EQ) and self._is_decisive(node)):
            return None
        for column, row in ((left, right), (right, left)):
            column, row = self._without_parentheses(column), self._without_parentheses(row)
            if (
                isinstance(column, sqlglot_exp.Column)
                and isinstance(row, sqlglot_exp.Column)
                and self._affinities(column) == ("TEXT", "TEXT")
                and self._affinities(row) == ("BLOB", "NONE")
            ):
                guard = parse_expression(f"typeof({self._sql(row)}) NOT IN ('integer', 'real')")
                return sqlglot_exp.Paren(this=sqlglot_exp.And(this=node.copy(), expression=guard))
        return None

    @staticmethod
    def _without_parentheses(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        while isinstance(node, sqlglot_exp.Paren):
            node = node.this
        return node

    @staticmethod
    def _without_collate(operand: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """A copy of ``operand`` without the COLLATE that ``_collation`` sees in it (behind parentheses, a unary plus
        and a CAST)."""
        copy = operand.copy()
        node = copy
        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Pos, sqlglot_exp.Cast)) and not isinstance(node, sqlglot_exp.TryCast):
            node = node.this
        if not isinstance(node, sqlglot_exp.Collate):
            return copy
        if node is copy:
            return node.this
        node.replace(node.this)
        return copy

    @staticmethod
    def _distributed(node: sqlglot_exp.Expr, pair: Converted) -> sqlglot_exp.Expr:
        """``node`` over the operands ``pair``, with the comparison inside the branches of the conversion. The converted
        value of the first branch is read without an affinity, as the CASE it replaces was (a CAST has one, and the
        engine would convert the other operand to it). It is a number, for which no collation applies, or the text of
        one, which is compared by the collation of the operands as the original compares them."""
        conversion = (pair.left, pair.right)[pair.converted]
        assert isinstance(conversion, sqlglot_exp.Case)  # what ``_numeric`` and ``_text`` build
        branch = conversion.args["ifs"][0]

        _repeated((pair.left, pair.right)[1 - pair.converted])  # the operand that is not converted is in both branches

        def compare(value: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            operands = [pair.left.copy(), pair.right.copy()]
            operands[pair.converted] = value.copy()
            return type(node)(this=operands[0], expression=operands[1])

        converted_value = sqlglot_exp.Pos(this=sqlglot_exp.Paren(this=branch.args["true"]))
        return sqlglot_exp.Case(
            ifs=[sqlglot_exp.If(this=branch.this.copy(), true=compare(converted_value))],
            default=compare(conversion.args["default"]),
        )

    def _row_comparison(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """A comparison of row values ``(a, b) < (c, d)`` is the comparison of their elements in turn, each as the
        scalar comparison it is (SQLite applies the affinity and the collation of each pair): rewritten as that, so
        that each pair is converted as the original converts it. A row value that is not compared with another of
        the same size (a subquery) is not resolved."""
        left, right = self._peel(node.this), self._peel(node.expression)
        if not any(self.carried(c) is not None for c in node.find_all(sqlglot_exp.Column)):
            return node
        if not (isinstance(left, sqlglot_exp.Tuple) and isinstance(right, sqlglot_exp.Tuple)) or len(left.expressions) != len(
            right.expressions
        ):
            raise AffinityUnresolved(self._shown(node))
        self._require_collation_free(node)
        pairs = [(_element(a), _element(b)) for a, b in zip(left.expressions, right.expressions)]
        _repeated(*left.expressions, *right.expressions)  # each is repeated in the comparisons of the pairs
        kind = type(node)
        if kind in (sqlglot_exp.EQ, sqlglot_exp.NullSafeEQ):
            parts: List[sqlglot_exp.Expr] = [kind(this=a.copy(), expression=b.copy()) for a, b in pairs]
            joined = _joined(sqlglot_exp.And, parts)
        elif kind in (sqlglot_exp.NEQ, sqlglot_exp.NullSafeNEQ):
            parts = [kind(this=a.copy(), expression=b.copy()) for a, b in pairs]
            joined = _joined(sqlglot_exp.Or, parts)
        elif kind in (sqlglot_exp.LT, sqlglot_exp.LTE, sqlglot_exp.GT, sqlglot_exp.GTE):
            # lexicographic: the first pair that differs decides, the last one by the operator itself
            strict = sqlglot_exp.LT if kind in (sqlglot_exp.LT, sqlglot_exp.LTE) else sqlglot_exp.GT
            parts = []
            joined = None
            for position in reversed(range(len(pairs))):
                a, b = pairs[position]
                last = position == len(pairs) - 1
                decided = (kind if last else strict)(this=a.copy(), expression=b.copy())
                parts.append(decided)
                if joined is None:
                    joined = decided
                else:
                    equal = sqlglot_exp.EQ(this=a.copy(), expression=b.copy())
                    parts.append(equal)
                    joined = sqlglot_exp.Or(
                        this=decided, expression=sqlglot_exp.Paren(this=sqlglot_exp.And(this=equal, expression=sqlglot_exp.Paren(this=joined)))
                    )
        else:
            raise AffinityUnresolved(self._shown(node))
        assert joined is not None
        result = sqlglot_exp.Paren(this=joined)  # so that each part has a parent to be replaced in
        self.changed = True
        for part in parts:
            self._apply(part)
        return result

    def _affinity_free(self, *nodes: sqlglot_exp.Expr) -> bool:
        """Whether every operand is read without an affinity already (a trigger row, an expression)."""
        return all(self._affinities(n)[1] == "NONE" for n in nodes)

    def _listed(self, node: sqlglot_exp.In) -> List[sqlglot_exp.Expr]:
        """The values of ``node``: ``IN (VALUES (1), (2))`` is the list ``IN (1, 2)`` (``IN ((1, 2), (3, 4))`` for a row
        value) where no value has an affinity of its own: the engine compares the operand with the values of a list as
        ``a = +x`` and with those of a VALUES as ``a = x``, which differ for a column or a CAST
        (test_sqlite_expression_fidelity.InListTests)."""
        values = node.args.get("expressions") or []
        if len(values) != 1 or not isinstance(values[0], sqlglot_exp.Values):
            return values
        operand = self._peel(node.this)
        elements = operand.expressions if isinstance(operand, sqlglot_exp.Tuple) else [operand]
        width = len(elements)
        rows = values[0].expressions
        if any(not isinstance(row, sqlglot_exp.Tuple) or len(row.expressions) != width for row in rows):
            raise AffinityUnresolved(self._shown(node))
        listed = [row if width > 1 else row.expressions[0] for row in rows]
        self._require_not_real(node, elements, listed)
        # a value that has an affinity of its own (a column, a CAST) is compared by it in a VALUES and by none in a list
        if any(self._affinities(element)[0] != "NONE" for row in rows for element in row.expressions):
            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, listed))
        node.set("expressions", listed)
        self.changed = True
        return listed

    def _require_collation_free(self, node: sqlglot_exp.Expr) -> None:
        """A comparison of rows is rewritten as the comparisons of its pairs, and a comparison with an explicit COLLATE
        hands it to the expression around it (the engine's comparison of rows does not): refused where there is one."""
        if any(True for _ in node.find_all(sqlglot_exp.Collate)):
            raise AffinityUnresolved(self._shown(node))

    def _written_out(self, operand: sqlglot_exp.Expr, values: List[sqlglot_exp.Expr]) -> str:
        """``operand = value OR operand = value``: the comparisons that an ``IN`` of values stands for, each of which the
        rewrite converts as the original's ``=`` is (the remedy of a list that the rewrite cannot compare as the engine
        does)."""

        left = self._shown(operand)
        return " OR ".join(f"{left} = {self._shown(value)}" for value in values)

    def _require_not_real(self, node: sqlglot_exp.In, elements: List[sqlglot_exp.Expr], values: List[sqlglot_exp.Expr]) -> None:
        """A REAL operand is converted differently when it is compared with the rows of a VALUES (a list of row values is
        one) than with a list or with ``=``: the text '9007199254740993' becomes the integer for the latter and the float
        for the former (measured, test_sqlite_expression_fidelity.InListTests): not rewritten as a list of comparisons."""
        if any(self._affinities(element)[0] == "REAL" for element in elements):
            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, values))

    def _in(self, node: sqlglot_exp.In) -> None:
        values = self._listed(node)
        if not values and node.args.get("query") is None:
            return  # ``x IN ()`` is false and ``x NOT IN ()`` true whatever x is: nothing is compared
        if (node.args.get("query") is not None or not values) and isinstance(self._peel(node.this), sqlglot_exp.Tuple):
            if any(self.carried(c) is not None for c in node.this.find_all(sqlglot_exp.Column)):
                raise AffinityUnresolved(self._shown(node))
            return
        if node.args.get("query") is not None or not values:
            # the engine compares by the affinity of the operand and the subquery's column: only an operand that has
            # its original affinity already is compared as the original is
            if self._is_carried(node.this):
                self._replace(node.this, node.this)
            elif self._involves_row(node.this):
                raise AffinityUnresolved(self._shown(node))
            return
        left = node.this
        if isinstance(self._peel(left), sqlglot_exp.Tuple):
            self._row_in(node, values)
            return
        if not self._involves_row(left, *values):
            return
        left_pair = self._affinities(left)
        # the values of a list have no affinity, whatever they are, and a list is not compared by their collation
        if left_pair[0] == left_pair[1] or all(self._value_converts_alike(left, left_pair, value) for value in values):
            return  # the engine's own conversions are the original's (and its index on the operand stays usable)
        left_aff = left_pair[0]
        converted: List[sqlglot_exp.Expr] = []
        changed = False
        new_left = self._bare(left)
        for value in values:
            pair = self._converted(left, value, left_aff, "NONE")
            if pair is not None:
                converted.append(pair.right)
                changed = True
            else:
                converted.append(self._bare(value))
        changed = changed or not self._affinity_free(left)
        if changed:
            # the operand is read as it is (a column keeps its collation behind a unary plus), but a value that is
            # converted loses an explicit COLLATE of its own, which decides the comparison unless the operand has one
            if not self._collation(left)[1] and any(
                c.find_ancestor(sqlglot_exp.In) is node for v in values for c in v.find_all(sqlglot_exp.Collate)
            ):
                raise AffinityUnresolved(self._shown(node))
            node.set("this", new_left)
            node.set("expressions", converted)
            self.changed = True

    def _value_converts_alike(self, left: sqlglot_exp.Expr, left_pair: Tuple[str, str], value: sqlglot_exp.Expr) -> bool:
        """Whether the engine compares the operand ``left`` with a value of an IN list as the original does: the value
        has no affinity in either, and holds what the affinity of its column made of it."""
        try:
            held = self._affinities(value)[0]
        except AffinityUnresolved:
            held = "NONE"
        return self._converts_alike(left, value, (left_pair, ("NONE", "NONE")), (left_pair[0], held))

    def _row_in(self, node: sqlglot_exp.In, values: List[sqlglot_exp.Expr]) -> None:
        """``(a, b) IN ((1, 2), (3, 4))`` is ``(a, b) = (1, 2) OR (a, b) = (3, 4)``."""
        if not any(self.carried(c) is not None for c in node.find_all(sqlglot_exp.Column)):
            return
        self._require_not_real(node, self._peel(node.this).expressions, values)
        self._require_collation_free(node)
        # the engine compares every row by the affinities of the LAST row's elements (a list of rows is a compound select
        # of VALUES), which the comparison of each row by its own would not reproduce: a value that has an affinity of its
        # own (a column, a CAST) is refused, as it is in a VALUES (``_listed``)
        rows = [self._peel(row) for row in values]
        # (a value that is not a row is invalid SQL, which the engine rejects: refused all the same)
        if any(not isinstance(row, sqlglot_exp.Tuple) for row in rows) or any(
            self._affinities(element)[0] != "NONE" for row in rows for element in row.expressions
        ):
            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, values))
        _repeated(node.this)  # it is repeated for each value
        equals: List[sqlglot_exp.Expr] = [sqlglot_exp.EQ(this=node.this.copy(), expression=value.copy()) for value in values]
        joined = _joined(sqlglot_exp.Or, equals)
        node.replace(sqlglot_exp.Paren(this=joined))
        self.changed = True
        for equal in equals:
            self._apply(equal)

    def _between(self, node: sqlglot_exp.Between) -> None:
        operand, low, high = node.this, node.args["low"], node.args["high"]
        if not self._involves_row(operand, low, high):
            return
        # x BETWEEN a AND b is x >= a AND x <= b, each with its own comparison
        _repeated(operand)
        # the AND of two comparisons has the explicit COLLATE of a bound for the expression around it, a BETWEEN has not
        self._require_collation_free(low)
        self._require_collation_free(high)
        lower = sqlglot_exp.GTE(this=operand.copy(), expression=low.copy())
        upper = sqlglot_exp.LTE(this=operand.copy(), expression=high.copy())
        before, self.changed = self.changed, False
        lower = self._apply(lower)
        upper = self._apply(upper)
        rewritten, self.changed = self.changed, before or self.changed
        if rewritten:
            node.replace(sqlglot_exp.Paren(this=sqlglot_exp.And(this=lower, expression=upper)))

    def _case(self, node: sqlglot_exp.Case) -> None:
        base = node.this
        if base is None:
            return
        conditions = [branch.this for branch in node.args.get("ifs", [])]
        if not self._involves_row(base, *conditions):
            return
        # CASE x WHEN v is CASE WHEN x = v: each with its own comparison
        _repeated(base)
        branches = []
        for branch in node.args.get("ifs", []):
            equal = self._apply(sqlglot_exp.EQ(this=base.copy(), expression=branch.this.copy()))
            branches.append(sqlglot_exp.If(this=equal, true=branch.args["true"].copy()))
        node.set("this", None)
        node.set("ifs", branches)
        self.changed = True


def original_affinity(expr: str) -> str:
    """The affinity of the expression ``expr`` in the original view (that of a CAST, none for any other expression
    that is not a column); raises ``AffinityUnresolved`` for a column or a subquery."""
    return _Rewriter(lambda _column: None).affinity(parse_expression(expr))
