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
engine converts nothing of its own. An operand whose affinity is not known without running the query (a subquery) is
refused: the caller reports it.
"""

from __future__ import annotations

from typing import Callable, List, NamedTuple, Optional, Tuple

import sqlglot
from sqlglot import exp as sqlglot_exp

from .engines import Dialect
from .sql_frontend import _matview_generate, _sqlglot_dialect, _sqlite_type_affinity, parse_sql_ast

_NUMERIC = frozenset({"INTEGER", "REAL", "NUMERIC"})
_KNOWN = _NUMERIC | {"NONE", "BLOB", "TEXT"}
_COMPARISONS = (
    sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE,
    sqlglot_exp.NullSafeEQ, sqlglot_exp.NullSafeNEQ,
)


class AffinityUnresolved(Exception):
    """An operand of a comparison with a trigger row has an affinity that is not known without running the query."""


class CarriedColumn(NamedTuple):
    """What ``carried`` says of a column that stands for a column of the original view: the affinity and the
    collation the original's column has, and the affinity the column it is read as has (none for a trigger row, whose
    ``NEW.g`` keeps the collation of ``g``). ``collation`` is None for a value that is not a column (an aggregate): it
    defers to the other operand's, where a column's own (``BINARY`` by default) does not."""

    original: str
    actual: str
    collation: Optional[str] = "BINARY"


Carried = Callable[[sqlglot_exp.Column], Optional[CarriedColumn]]


def exact_comparisons(expr: str, carried: Carried) -> str:
    """``expr`` with every comparison that has a carried column as an operand rewritten to compare as the original
    view's column does. ``carried(column)`` is ``(original affinity, actual affinity)`` of a column that stands for
    another, None for any other column. Raises ``AffinityUnresolved``."""
    root = parse_sql_ast(f"SELECT {expr}", dialect=Dialect.SQLITE)
    item = root.expressions[0]
    if not any(carried(n) is not None for n in item.find_all(sqlglot_exp.Column)):
        return expr
    wrapper = sqlglot_exp.Paren(this=item)
    root.set("expressions", [wrapper])
    walker = _Rewriter(carried)
    for node in reversed(list(wrapper.find_all(*_COMPARISONS, sqlglot_exp.In, sqlglot_exp.Between, sqlglot_exp.Case))):
        walker.rewrite(node)
    if not walker.changed:
        return expr
    return _matview_generate(wrapper.this, _sqlglot_dialect(Dialect.SQLITE))


def _joined(connective: type, operands: List[sqlglot_exp.Expr]) -> sqlglot_exp.Expr:
    """``operands`` joined left to right by ``connective`` (``And`` or ``Or``)."""
    joined = operands[0]
    for operand in operands[1:]:
        joined = connective(this=joined, expression=operand)
    return joined


class _Rewriter:
    def __init__(self, carried: Carried) -> None:
        self.carried = carried
        self.changed = False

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
                raise AffinityUnresolved(node.sql(dialect="sqlite"))
            return found.original, found.actual
        if isinstance(node, sqlglot_exp.Cast) and not isinstance(node, sqlglot_exp.TryCast):
            target = node.args.get("to")
            declared = _sqlite_type_affinity(target.sql(dialect="sqlite")) if target is not None else "NONE"
            return declared, declared
        if isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Select, sqlglot_exp.Exists, sqlglot_exp.Window)):
            raise AffinityUnresolved(node.sql(dialect="sqlite"))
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
                raise AffinityUnresolved(node.sql(dialect="sqlite"))
            return found.collation, False
        if isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
            return None, False
        scope = node.find_ancestor(sqlglot_exp.Select)
        if any(c.find_ancestor(sqlglot_exp.Select) is scope for c in node.find_all(sqlglot_exp.Collate)):
            raise AffinityUnresolved(node.sql(dialect="sqlite"))
        return None, False

    def _winning_collation(self, left: sqlglot_exp.Expr, right: sqlglot_exp.Expr) -> str:
        """The collation the engine compares ``left`` with ``right`` by (``sqlite3BinaryCompareCollSeq``): an explicit
        COLLATE, the left operand's before the right's, else the collation of the left operand's column, else the
        right's, else BINARY."""
        left_name, left_explicit = self._collation(left)
        right_name, right_explicit = self._collation(right)
        if left_explicit:
            return left_name or "BINARY"
        if right_explicit:
            return right_name or "BINARY"
        return left_name or right_name or "BINARY"

    @staticmethod
    def _collated(node: sqlglot_exp.Expr, collation: str) -> sqlglot_exp.Expr:
        return sqlglot_exp.Collate(
            this=sqlglot_exp.Paren(this=node), expression=sqlglot_exp.Identifier(this=collation, quoted=True)
        )

    # -- the conversions ---------------------------------------------------------------------------

    @staticmethod
    def _sql(node: sqlglot_exp.Expr) -> str:
        return _matview_generate(node, _sqlglot_dialect(Dialect.SQLITE))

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

    def _numeric(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        peeled = self._peel(node)
        if self._is_number_or_null(peeled):
            return node.copy()  # a number or NULL is what NUMERIC affinity would make of it
        if isinstance(peeled, sqlglot_exp.Literal) and peeled.is_string:
            if self._plain_integer(peeled.name):
                return sqlglot_exp.Literal.number(peeled.name)  # '5' is the number 5 under NUMERIC affinity
            if peeled.name.isascii() and peeled.name.isalpha():
                return node.copy()  # a word is not a number: NUMERIC affinity leaves it as text
        x = self._sql(self._bare(node))
        return sqlglot.parse_one(
            f"CASE WHEN typeof({x}) = 'text' AND CAST({x} AS NUMERIC) = {x} THEN CAST({x} AS NUMERIC) ELSE {x} END",
            read="sqlite",
        )

    def _text(self, node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        peeled = self._peel(node)
        if self._is_string_or_null(peeled):
            return node.copy()  # a string or NULL is what TEXT affinity would make of it
        negative = isinstance(peeled, sqlglot_exp.Neg) and peeled.this.name != "0"
        digits = peeled.this if negative else peeled
        if isinstance(digits, sqlglot_exp.Literal) and not digits.is_string and self._plain_integer(digits.name):
            return sqlglot_exp.Literal.string(("-" if negative else "") + digits.name)  # the text of the integer 5 is '5'
        x = self._sql(self._bare(node))
        return sqlglot.parse_one(
            f"CASE WHEN typeof({x}) IN ('integer', 'real') THEN CAST({x} AS TEXT) ELSE {x} END", read="sqlite"
        )

    def _converted(self, left: sqlglot_exp.Expr, right: sqlglot_exp.Expr, left_aff: str, right_aff: str) -> Optional[tuple]:
        """The two operands of a comparison of operands with these affinities, converted as the rules say, or None
        when the rules convert nothing."""
        left_numeric, right_numeric = left_aff in _NUMERIC, right_aff in _NUMERIC
        if left_numeric and not right_numeric:
            return self._bare(left), self._numeric(right)
        if right_numeric and not left_numeric:
            return self._numeric(left), self._bare(right)
        if not left_numeric and not right_numeric:
            if left_aff == "TEXT" and right_aff == "NONE":
                return self._bare(left), self._text(right)
            if right_aff == "TEXT" and left_aff == "NONE":
                return self._text(left), self._bare(right)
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
        raise AffinityUnresolved(node.sql(dialect="sqlite"))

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
        return "NUMERIC" if own in _NUMERIC else own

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
            self._comparison(node)

    def _involves_row(self, *nodes: sqlglot_exp.Expr) -> bool:
        return any(self._is_carried(n) for n in nodes if n is not None)

    def _comparison(self, node: sqlglot_exp.Expr) -> None:
        left, right = node.this, node.expression
        if isinstance(self._peel(left), sqlglot_exp.Tuple) or isinstance(self._peel(right), sqlglot_exp.Tuple):
            self._row_comparison(node)
            return
        if not self._involves_row(left, right):
            return
        try:
            pairs = (self._affinities(left), self._affinities(right))
        except AffinityUnresolved:
            # an operand of an affinity only the engine knows (a subquery, a column of another table): the engine
            # is left to convert, and the carried operand must be read as the original is
            for side in ("this", "expression"):
                operand = node.args[side]
                if self._is_carried(operand):
                    self._replace(operand, operand)
            return
        if self._converts_alike(left, right, pairs):
            return  # the engine's own conversions are the original's
        pair = self._converted(left, right, self.affinity(left), self.affinity(right))
        if pair is None and self._affinity_free(left, right):
            return
        if pair is None:
            pair = (self._bare(left), self._bare(right))
        # The operands are now a CASE or a column read behind a unary plus: only the collation of a column and of a
        # COLLATE survives that, so the one the engine chose for the original comparison is named, on the operand that
        # was converted (the other one may be an indexed column that a COLLATE would stop the engine from using).
        operands = list(pair)
        if {self._collation(left)[0], self._collation(right)[0]} - {None, "BINARY"}:  # else every collation is BINARY
            converted = [isinstance(n, (sqlglot_exp.Case, sqlglot_exp.Pos)) for n in pair]
            index = 0 if converted[0] and not converted[1] else 1
            operands[index] = self._collated(operands[index], self._winning_collation(left, right))
        node.set("this", operands[0])
        node.set("expression", operands[1])
        self.changed = True

    def _row_comparison(self, node: sqlglot_exp.Expr) -> None:
        """A comparison of row values ``(a, b) < (c, d)`` is the comparison of their elements in turn, each as the
        scalar comparison it is (SQLite applies the affinity and the collation of each pair): rewritten as that, so
        that each pair is converted as the original converts it. A row value that is not compared with another of
        the same size (a subquery) is not resolved."""
        left, right = self._peel(node.this), self._peel(node.expression)
        if not any(self.carried(c) is not None for c in node.find_all(sqlglot_exp.Column)):
            return
        if not (isinstance(left, sqlglot_exp.Tuple) and isinstance(right, sqlglot_exp.Tuple)) or len(left.expressions) != len(
            right.expressions
        ):
            raise AffinityUnresolved(node.sql(dialect="sqlite"))
        pairs = list(zip(left.expressions, right.expressions))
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
            raise AffinityUnresolved(node.sql(dialect="sqlite"))
        node.replace(sqlglot_exp.Paren(this=joined))
        self.changed = True
        for part in parts:
            self._comparison(part)

    def _affinity_free(self, *nodes: sqlglot_exp.Expr) -> bool:
        """Whether every operand is read without an affinity already (a trigger row, an expression)."""
        return all(self._affinities(n)[1] == "NONE" for n in nodes)

    def _in(self, node: sqlglot_exp.In) -> None:
        values = node.args.get("expressions")
        if (node.args.get("query") is not None or not values) and isinstance(self._peel(node.this), sqlglot_exp.Tuple):
            if any(self.carried(c) is not None for c in node.this.find_all(sqlglot_exp.Column)):
                raise AffinityUnresolved(node.sql(dialect="sqlite"))
            return
        if node.args.get("query") is not None or not values:
            # the engine compares by the affinity of the operand and the subquery's column: only an operand that has
            # its original affinity already is compared as the original is
            if self._is_carried(node.this):
                self._replace(node.this, node.this)
            elif self._involves_row(node.this):
                raise AffinityUnresolved(node.sql(dialect="sqlite"))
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
                converted.append(pair[1])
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
                raise AffinityUnresolved(node.sql(dialect="sqlite"))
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
        equals: List[sqlglot_exp.Expr] = [sqlglot_exp.EQ(this=node.this.copy(), expression=value.copy()) for value in values]
        joined = _joined(sqlglot_exp.Or, equals)
        node.replace(sqlglot_exp.Paren(this=joined))
        self.changed = True
        for equal in equals:
            self._comparison(equal)

    def _between(self, node: sqlglot_exp.Between) -> None:
        operand, low, high = node.this, node.args["low"], node.args["high"]
        if not self._involves_row(operand, low, high):
            return
        # x BETWEEN a AND b is x >= a AND x <= b, each with its own comparison
        lower = sqlglot_exp.GTE(this=operand.copy(), expression=low.copy())
        upper = sqlglot_exp.LTE(this=operand.copy(), expression=high.copy())
        before, self.changed = self.changed, False
        self._comparison(lower)
        self._comparison(upper)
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
        branches = []
        for branch in node.args.get("ifs", []):
            equal = sqlglot_exp.EQ(this=base.copy(), expression=branch.this.copy())
            self._comparison(equal)
            branches.append(sqlglot_exp.If(this=equal, true=branch.args["true"].copy()))
        node.set("this", None)
        node.set("ifs", branches)
        self.changed = True


def original_affinity(expr: str) -> str:
    """The affinity of the expression ``expr`` in the original view (that of a CAST, none for any other expression
    that is not a column); raises ``AffinityUnresolved`` for a column or a subquery."""
    item = parse_sql_ast(f"SELECT {expr}", dialect=Dialect.SQLITE).expressions[0]
    return _Rewriter(lambda _column: None).affinity(item)
