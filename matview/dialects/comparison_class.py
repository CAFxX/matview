"""The comparison class of a MariaDB expression: which of integer, exact decimal,
approximate real, string and temporal a value can be, worked out
from the query text and the column types of the base tables.

MariaDB answers ``IN``, ``= ANY`` and ``<> ALL`` wrongly when the left side is a bare
aggregate and the subquery yields the same numeric class (see
`matview.dialects.mysql._refuse_aggregate_left_side`). A class set holds every class
the value may have, so that what cannot be worked out (an unknown function, a column of
an unknown table or type) widens to all of them and the caller refuses, never admits.
The rules were checked against the server's own result types
(`test_comparison_class.py`): where MariaDB surprises (an unsigned, YEAR or BIT integer beside
a signed one gives a decimal, NULL in arithmetic gives a double, a date plus a scale-0
decimal gives an integer, so does the negation of a negative constant) the set is wider,
never narrower. Where an argument picks the class (a rounding scale other than a non-negative
integer literal, ``+ INTERVAL``) the answer is every class.
"""

from __future__ import annotations
import enum
import functools
from typing import AbstractSet, Callable, Dict, FrozenSet, List, Optional
from sqlglot import exp as sqlglot_exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope
from ..aggregate_semantics import is_aggregate_call


class ComparisonClass(enum.Enum):
    INT = "integer"
    DECIMAL = "exact decimal"
    REAL = "approximate real"
    STRING = "string"
    TEMPORAL = "temporal"  # numeric in arithmetic, never of a numeric class when compared
    ODD_INT = "unsigned, year or bit integer"  # internal: an integer whose mix with a signed one is a decimal


ClassSet = FrozenSet[ComparisonClass]
INT, DEC, REAL, STR, TEMPORAL, ODD_INT = ComparisonClass
ANY_CLASS: ClassSet = frozenset({INT, DEC, REAL, STR, TEMPORAL})  # (ODD_INT is never reported: see `_reported`)
NUMERIC_CLASSES: ClassSet = frozenset({INT, DEC, REAL})
_NO_CLASS: ClassSet = frozenset()  # NULL: compares with anything
_RANK = {INT: 0, ODD_INT: 0, DEC: 1, REAL: 2}

_TYPE = sqlglot_exp.DataType.Type
_DATA_TYPE_CLASS = {
    **dict.fromkeys((_TYPE.TINYINT, _TYPE.SMALLINT, _TYPE.MEDIUMINT, _TYPE.INT, _TYPE.BIGINT, _TYPE.BOOLEAN), frozenset({INT})),
    **dict.fromkeys(
        (_TYPE.UTINYINT, _TYPE.USMALLINT, _TYPE.UMEDIUMINT, _TYPE.UINT, _TYPE.UBIGINT, _TYPE.YEAR, _TYPE.BIT),
        frozenset({ODD_INT}),
    ),
    **dict.fromkeys((_TYPE.DECIMAL, _TYPE.BIGDECIMAL), frozenset({DEC})),
    **dict.fromkeys((_TYPE.FLOAT, _TYPE.DOUBLE), frozenset({REAL})),
    **dict.fromkeys(
        (_TYPE.CHAR, _TYPE.VARCHAR, _TYPE.TEXT, _TYPE.MEDIUMTEXT, _TYPE.LONGTEXT, _TYPE.TINYTEXT, _TYPE.BINARY,
         _TYPE.VARBINARY, _TYPE.BLOB, _TYPE.MEDIUMBLOB, _TYPE.LONGBLOB, _TYPE.TINYBLOB, _TYPE.JSON),
        frozenset({STR}),
    ),
    **dict.fromkeys((_TYPE.ENUM, _TYPE.SET), frozenset({STR, ODD_INT})),  # text, but their index in arithmetic
    **dict.fromkeys((_TYPE.DATE, _TYPE.DATETIME, _TYPE.TIMESTAMP, _TYPE.TIME), frozenset({TEMPORAL})),
}  # anything else (spatial, INET6, UUID, ...) is left unclassified: every class

_E = sqlglot_exp
# What a function or aggregate yields whatever its arguments are.
_FIXED_CLASS: Dict[type, ClassSet] = {
    **dict.fromkeys(
        (_E.Count, _E.Length, _E.Year, _E.Month, _E.Day, _E.DayOfWeek, _E.DayOfMonth, _E.DayOfYear, _E.Hour,
         _E.Minute, _E.Second, _E.Quarter, _E.Week, _E.Ascii, _E.StrPosition, _E.Sign, _E.DateDiff),
        frozenset({INT}),
    ),
    **dict.fromkeys(
        (_E.BitwiseOrAgg, _E.BitwiseAndAgg, _E.BitwiseXorAgg, _E.BitwiseAnd, _E.BitwiseOr, _E.BitwiseXor,
         _E.BitwiseNot, _E.BitwiseLeftShift, _E.BitwiseRightShift),
        frozenset({ODD_INT}),
    ),
    **dict.fromkeys((_E.BitwiseCount, _E.IntDiv), frozenset({INT, ODD_INT})),
    **dict.fromkeys((_E.Stddev, _E.StddevPop, _E.StddevSamp, _E.Variance, _E.VariancePop), frozenset({REAL})),
    **dict.fromkeys(
        (_E.Concat, _E.ConcatWs, _E.Upper, _E.Lower, _E.Substring, _E.Trim, _E.Replace, _E.Left, _E.Right, _E.Repeat,
         _E.Reverse, _E.TimeToStr, _E.Hex, _E.MD5, _E.SHA, _E.SHA2, _E.GroupConcat),
        frozenset({STR}),
    ),
}
_STRING_AGGREGATES = frozenset({"JSON_ARRAYAGG", "JSON_OBJECTAGG"})  # parsed as anonymous functions

# Predicates and connectives yield 0, 1 or NULL.
_BOOLEAN_NODES = (_E.Boolean, _E.Predicate, _E.Connector, _E.Not, _E.Is, _E.Exists)
# What an `INTERVAL n unit` may be written under: operators, predicates and parentheses.
_OPERATOR_NODES = (_E.Interval, _E.Binary, _E.Unary, _E.Paren, _E.Predicate)


def _reported(classes: ClassSet) -> ClassSet:
    """What callers see: an unsigned, YEAR or BIT integer is an integer (it matters only when mixed with others)."""
    return frozenset(INT if c is ODD_INT else c for c in classes)


def _of_data_type(declared: sqlglot_exp.DataType | str) -> ClassSet:
    if isinstance(declared, str):
        try:
            declared = sqlglot_exp.DataType.build(declared, dialect="mysql")
        except SqlglotError:  # a type sqlglot cannot read (INET6, POINT, ...)
            return ANY_CLASS
    return _DATA_TYPE_CLASS.get(declared.this, ANY_CLASS)


def _operand(c: ComparisonClass) -> ClassSet:
    """The classes an arithmetic operand takes: a string is read as a double, a temporal value as an
    integer or (with fractional seconds) a decimal."""
    return frozenset({REAL}) if c is STR else frozenset({INT, DEC}) if c is TEMPORAL else frozenset({c})


def _wider(a: ComparisonClass, b: ComparisonClass) -> ClassSet:
    if a is b:
        return frozenset({a})
    if _RANK[a] == _RANK[b]:  # a signed and an odd integer
        return frozenset({a, b})
    return frozenset({max(a, b, key=_RANK.__getitem__)})


def _arithmetic(left: ClassSet, right: ClassSet) -> ClassSet:
    """``left op right``. NULL is a double here; a date or time beside an exact decimal may be an integer."""
    result: set = set()
    for a in left or frozenset({REAL}):
        for b in right or frozenset({REAL}):
            pairs = {part for x in _operand(a) for y in _operand(b) for part in _wider(x, y)}
            result |= pairs | ({INT} if DEC in pairs and TEMPORAL in (a, b) else set())
    return frozenset(result)


def _arms(left: ClassSet, right: ClassSet, mixed_with_string: ClassSet = frozenset({STR})) -> ClassSet:
    """The class of the arms of a CASE, a COALESCE or a UNION: the wider number, a string beside a number
    (``mixed_with_string``), an integer or a decimal or a string where an odd integer meets another
    arm (a BIT value in a UNION is a string), and every class where a temporal value meets another kind."""
    if not left or not right:  # NULL, typed as a signed integer
        other = left or right
        return other | ({DEC, STR} if ODD_INT in other else set())
    result: set = set()
    for a in left:
        for b in right:
            if a is b is TEMPORAL:  # DATE beside TIME, ...
                result |= {TEMPORAL, STR}
            elif TEMPORAL in (a, b) and a is not b:
                result |= ANY_CLASS
            elif ODD_INT in (a, b):
                result |= {a, b, INT, DEC, STR} | (mixed_with_string if STR in (a, b) else set())
            elif a is b:
                result.add(a)
            elif STR in (a, b):
                result |= mixed_with_string
            else:
                result |= _wider(a, b)
    return frozenset(result)


def _is_set_operation(scope: Scope) -> bool:
    return isinstance(scope.expression, sqlglot_exp.SetOperation)


def _first_arm(scope: Scope) -> Scope:
    while _is_set_operation(scope):
        scope = scope.set_operation_scopes[0]
    return scope


def _output_names(scope: Scope) -> Optional[List[str]]:
    """The lower-cased names of the output columns of a derived table or CTE, or None where
    positions cannot be told (a star): a column list renames the leading outputs."""
    projections = _first_arm(scope).expression.expressions
    if any(p.is_star for p in projections):
        return None
    names = [p.alias_or_name.lower() for p in projections]
    owner = scope.expression.parent  # the CTE or the derived table, which carry the column list
    alias = None if owner is None else owner.args.get("alias")
    listed = [c.name.lower() for c in alias.columns] if alias is not None else []
    return listed + names[len(listed):]


def _source_of(column: sqlglot_exp.Column, scope: Scope) -> Optional[sqlglot_exp.Table | Scope]:
    """The table, derived table or CTE of this query block that ``column`` names, or None where it is an
    outer (correlated) or ambiguous reference."""
    alias = column.table.lower()
    candidates = [source for key, source in scope.sources.items() if not alias or key.lower() == alias]
    return candidates[0] if len(candidates) == 1 else None


def _is_nonnegative_scale(scale: sqlglot_exp.Expr) -> bool:
    """A numeric literal MariaDB reads as the non-negative integer it spells: not a string (the
    server reads '9223372036854775808' as negative) and within a signed 64-bit integer."""
    return isinstance(scale, sqlglot_exp.Literal) and not scale.is_string and scale.name.isdigit() and int(scale.name) < 2**63


class ComparisonClasses:
    """Classes of the expressions of one parsed query. ``column_type(table, column)``
    gives the declared type of a base-table column (both lower-cased), or None."""

    def __init__(
        self,
        root: sqlglot_exp.Expr,
        column_type: Callable[[str, str], Optional[str]],
        aggregates: AbstractSet[str],
    ) -> None:
        self._column_type = column_type
        self._aggregates = frozenset(aggregates)
        self._scopes = {}
        scope = build_scope(root)
        if scope is not None:
            for each in scope.traverse():
                self._scopes[id(each.expression)] = each

    def of_aggregate(self, call: sqlglot_exp.Expr) -> ClassSet:
        """The class of an aggregate call over the rows of its own query block."""
        return _reported(self._of_aggregate(call))

    def of_output(self, query: sqlglot_exp.Expr) -> ClassSet:
        """The class of the (single) output column of a subquery, set operation included."""
        query = query.unnest() if isinstance(query, (sqlglot_exp.Subquery, sqlglot_exp.Paren)) else query
        scope = self._scopes.get(id(query))
        return ANY_CLASS if scope is None else _reported(self._output(scope))

    def _of_aggregate(self, call: sqlglot_exp.Expr) -> ClassSet:
        fixed = _FIXED_CLASS.get(type(call))
        if fixed is not None:
            return fixed
        if isinstance(call, sqlglot_exp.Anonymous) and call.name.upper() in _STRING_AGGREGATES:
            return frozenset({STR})
        argument = self._of(call.this, self._scope_of(call))
        if isinstance(call, (sqlglot_exp.Min, sqlglot_exp.Max)):
            return argument or ANY_CLASS  # (MAX(NULL) is not NULL-typed)
        if isinstance(call, (sqlglot_exp.Sum, sqlglot_exp.Avg)):
            # MariaDB: exact input (or a temporal, YEAR, BIT or ENUM value) gives DECIMAL, a float, a string
            # or NULL a DOUBLE.
            return frozenset({REAL if c in (REAL, STR) else DEC for c in argument or {REAL}})
        return ANY_CLASS

    def _output(self, scope: Scope) -> ClassSet:
        if _is_set_operation(scope):
            return functools.reduce(_arms, [self._output(arm) for arm in scope.set_operation_scopes])
        projections = scope.expression.expressions
        if len(projections) != 1 or isinstance(projections[0], sqlglot_exp.Star):
            return ANY_CLASS
        return self._of(projections[0], scope)

    def _scope_of(self, node: sqlglot_exp.Expr) -> Optional[Scope]:
        block = node.find_ancestor(sqlglot_exp.Select)
        return None if block is None else self._scopes.get(id(block))

    def _of(self, node: Optional[sqlglot_exp.Expr], scope: Optional[Scope]) -> ClassSet:
        if node is None or scope is None:
            return ANY_CLASS
        if isinstance(node, (sqlglot_exp.Alias, sqlglot_exp.Paren)):
            return self._of(node.this, scope)
        # With an INTERVAL anywhere beneath an operator the result may be a date, a time or a string, and the
        # server binds unlike the parser: `a + INTERVAL 1 DAY ^ b` is `(a + INTERVAL 1 DAY) ^ b`, and
        # `INTERVAL 1 DAY + a = b` is the string `INTERVAL 1 DAY + (a = b)`.
        if isinstance(node, _OPERATOR_NODES) and node.find(sqlglot_exp.Interval) is not None:
            return ANY_CLASS
        if isinstance(node, _BOOLEAN_NODES):
            return frozenset({INT})
        if isinstance(node, sqlglot_exp.Neg):
            return self._of_negation(node.this, scope)
        if isinstance(node, sqlglot_exp.Distinct) and len(node.expressions) == 1:
            return self._of(node.expressions[0], scope)
        if isinstance(node, sqlglot_exp.Cast):
            return _of_data_type(node.to)
        if isinstance(node, sqlglot_exp.Null):
            return _NO_CLASS
        if isinstance(node, sqlglot_exp.Literal):
            if node.is_string:
                return frozenset({STR})
            text = node.name.lower()
            if "e" in text or "." in text:
                return frozenset({REAL if "e" in text else DEC})
            return frozenset({INT, ODD_INT, DEC} if len(text) > 18 else {INT})  # beyond 64 bits: unsigned, or a decimal
        if isinstance(node, sqlglot_exp.Column):
            return self._of_column(node, scope)
        if isinstance(node, (sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul, sqlglot_exp.Mod)):
            return _arithmetic(self._of(node.this, scope), self._of(node.expression, scope))
        if isinstance(node, sqlglot_exp.Div):  # always a decimal or a double
            operands = _arithmetic(self._of(node.this, scope), self._of(node.expression, scope))
            return frozenset(DEC if c in (INT, ODD_INT) else c for c in operands)
        if isinstance(node, (sqlglot_exp.Abs, sqlglot_exp.Round, sqlglot_exp.Trunc, sqlglot_exp.Floor, sqlglot_exp.Ceil)):
            scale = node.args.get("decimals")
            if scale is not None and not _is_nonnegative_scale(scale):
                return ANY_CLASS  # negative, NULL or computed: ROUND(bigint, -1) is a decimal, ROUND(1.5, NULL) a double
            argument = self._of(node.this, scope)
            result = _arithmetic(argument, frozenset({INT}))
            if isinstance(node, sqlglot_exp.Abs):
                return result
            # Rounding keeps a temporal value temporal; a decimal may come out as an integer. The parser reads
            # MariaDB 12's TRUNC, a datetime whatever its arguments, as TRUNCATE.
            temporal = TEMPORAL in argument or isinstance(node, sqlglot_exp.Trunc)
            return result | ({TEMPORAL} if temporal else set()) | ({INT} if DEC in result else set())
        if isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
            inner = self._scopes.get(id(node.unnest()))
            return ANY_CLASS if inner is None else self._output(inner)
        if isinstance(node, sqlglot_exp.Window):
            return ANY_CLASS
        if isinstance(node, (sqlglot_exp.AggFunc, sqlglot_exp.Anonymous)) and is_aggregate_call(
            node, self._aggregates, "mysql"
        ):
            return self._of_aggregate(node)
        fixed = _FIXED_CLASS.get(type(node))
        if fixed is not None:
            return fixed
        if isinstance(node, sqlglot_exp.Nullif):
            return self._of(node.this, scope)
        mixed_with_string, null_arm = frozenset({STR}), _NO_CLASS
        if isinstance(node, sqlglot_exp.Coalesce):
            arms = [node.this, *node.expressions]
        elif isinstance(node, (sqlglot_exp.Greatest, sqlglot_exp.Least)):
            arms = [node.this, *node.expressions]
            mixed_with_string, null_arm = frozenset({STR, REAL}), frozenset({REAL})  # compared as doubles
        elif isinstance(node, sqlglot_exp.If):
            arms = [node.args.get("true"), node.args.get("false")]
        elif isinstance(node, sqlglot_exp.Case):
            arms = [*(branch.args.get("true") for branch in node.args.get("ifs") or ()), node.args.get("default")]
        else:
            return ANY_CLASS
        result: Optional[ClassSet] = None
        for arm in arms:
            if arm is None:
                continue
            arm_class = self._of(arm, scope) or null_arm
            result = arm_class if result is None else _arms(result, arm_class, mixed_with_string)
        return ANY_CLASS if result is None else result

    def _of_negation(self, operand: sqlglot_exp.Expr, scope: Scope) -> ClassSet:
        """``-operand``. The negation of a negative integer constant is a decimal (``-(1 - 2)``, also through a
        derived table), which only a literal or a base-table column is surely not."""
        result = _arithmetic(self._of(operand, scope), frozenset({INT}))
        bare = operand.unnest()
        plain = isinstance(bare, sqlglot_exp.Literal) or (
            isinstance(bare, sqlglot_exp.Column) and isinstance(_source_of(bare, scope), sqlglot_exp.Table)
        )
        return result if plain or INT not in result and ODD_INT not in result else result | {DEC}

    def _of_column(self, column: sqlglot_exp.Column, scope: Scope) -> ClassSet:
        name = column.name.lower()
        source = _source_of(column, scope)
        if source is None:
            return ANY_CLASS
        if isinstance(source, sqlglot_exp.Table):
            data_type = self._column_type(source.name.lower(), name)
            return ANY_CLASS if data_type is None else _of_data_type(data_type)
        # A derived table or CTE: its output column of that name (the same position in every arm).
        names = _output_names(source)
        positions = [] if names is None else [i for i, each in enumerate(names) if each == name]
        return self._of_derived_column(source, positions[0]) if len(positions) == 1 else ANY_CLASS

    def _of_derived_column(self, scope: Scope, position: int) -> ClassSet:
        if _is_set_operation(scope):
            return functools.reduce(_arms, [self._of_derived_column(arm, position) for arm in scope.set_operation_scopes])
        projections = scope.expression.expressions
        if position >= len(projections):
            return ANY_CLASS
        return self._of(projections[position], scope)
