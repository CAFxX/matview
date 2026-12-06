"""The comparison class of a MariaDB expression: which of integer, exact decimal,
approximate real and other (string, temporal) a value can be, worked out from the
query text and the column types of the base tables.

MariaDB answers ``IN``, ``= ANY`` and ``<> ALL`` wrongly when the left side is a bare
aggregate and the subquery yields the same numeric class (see
`matview.dialects.mysql._refuse_aggregate_left_side`). The classes are sets of what an
expression may be, so that what cannot be worked out (a function, a column of an
unknown table) widens to every class and the caller refuses, never admits.
"""

from __future__ import annotations

import enum
import functools
from typing import AbstractSet, Callable, FrozenSet, List, Optional

from sqlglot import exp as sqlglot_exp
from sqlglot.optimizer.scope import Scope, build_scope

from ..aggregate_semantics import is_aggregate_call


class ComparisonClass(enum.Enum):
    INT = "integer"
    DECIMAL = "exact decimal"
    REAL = "approximate real"
    OTHER = "string or temporal"


ClassSet = FrozenSet[ComparisonClass]
ANY_CLASS: ClassSet = frozenset(ComparisonClass)
NUMERIC_CLASSES: ClassSet = frozenset({ComparisonClass.INT, ComparisonClass.DECIMAL, ComparisonClass.REAL})
_NO_CLASS: ClassSet = frozenset()  # NULL: compares with anything
_INT, _DEC, _REAL, _OTHER = ComparisonClass.INT, ComparisonClass.DECIMAL, ComparisonClass.REAL, ComparisonClass.OTHER

_TYPE = sqlglot_exp.DataType.Type
_DATA_TYPE_CLASS = {
    **dict.fromkeys(
        (_TYPE.TINYINT, _TYPE.SMALLINT, _TYPE.MEDIUMINT, _TYPE.INT, _TYPE.BIGINT, _TYPE.UTINYINT, _TYPE.USMALLINT,
         _TYPE.UMEDIUMINT, _TYPE.UINT, _TYPE.UBIGINT),
        _INT,
    ),
    **dict.fromkeys((_TYPE.DECIMAL, _TYPE.BIGDECIMAL), _DEC),
    **dict.fromkeys((_TYPE.FLOAT, _TYPE.DOUBLE), _REAL),
    **dict.fromkeys(
        (_TYPE.CHAR, _TYPE.VARCHAR, _TYPE.TEXT, _TYPE.MEDIUMTEXT, _TYPE.LONGTEXT, _TYPE.TINYTEXT, _TYPE.BINARY,
         _TYPE.VARBINARY, _TYPE.BLOB, _TYPE.MEDIUMBLOB, _TYPE.LONGBLOB, _TYPE.TINYBLOB, _TYPE.DATE, _TYPE.DATETIME,
         _TYPE.TIMESTAMP, _TYPE.TIME),
        _OTHER,
    ),
}  # BIT, YEAR, ENUM, SET, JSON and the rest are left unclassified (every class)


# Predicates and connectives yield 0, 1 or NULL.
_BOOLEAN_NODES = (
    sqlglot_exp.Boolean, sqlglot_exp.Predicate, sqlglot_exp.Connector, sqlglot_exp.Not, sqlglot_exp.Is,
    sqlglot_exp.Exists,
)


def _of_data_type(data_type: sqlglot_exp.DataType) -> ClassSet:
    cls = _DATA_TYPE_CLASS.get(data_type.this)
    return ANY_CLASS if cls is None else frozenset({cls})


_RANK = {_INT: 0, _DEC: 1, _REAL: 2}


def _combine(left: ClassSet, right: ClassSet, mixed: ComparisonClass) -> ClassSet:
    """The class of an operation on two operands: the wider number, or ``mixed`` for a
    string beside a number (``left`` or ``right`` empty is NULL, which takes the other)."""
    if not left or not right:
        return left or right
    return frozenset(
        a if a == b else mixed if _OTHER in (a, b) else max(a, b, key=_RANK.__getitem__)
        for a in left
        for b in right
    )


def _arithmetic(left: ClassSet, right: ClassSet) -> ClassSet:
    return _combine(left, right, _REAL)  # a string operand makes arithmetic approximate


def _arms(left: ClassSet, right: ClassSet) -> ClassSet:
    return _combine(left, right, _OTHER)  # the arms of a CASE or UNION: a string wins


def _is_set_operation(scope: Scope) -> bool:
    return isinstance(scope.expression, sqlglot_exp.SetOperation)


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
        if isinstance(call, (sqlglot_exp.Count, sqlglot_exp.BitwiseOrAgg, sqlglot_exp.BitwiseAndAgg,
                             sqlglot_exp.BitwiseXorAgg)):
            return frozenset({_INT})
        if isinstance(call, (sqlglot_exp.Stddev, sqlglot_exp.StddevPop, sqlglot_exp.StddevSamp,
                             sqlglot_exp.Variance, sqlglot_exp.VariancePop)):
            return frozenset({_REAL})
        argument = self._of(call.this, self._scope_of(call))
        if isinstance(call, (sqlglot_exp.Min, sqlglot_exp.Max)):
            return argument
        if isinstance(call, (sqlglot_exp.Sum, sqlglot_exp.Avg)):
            # MariaDB: exact input gives DECIMAL, anything else DOUBLE.
            return frozenset(_DEC if c in (_INT, _DEC) else _REAL for c in argument or (_INT,))
        return ANY_CLASS

    def of_output(self, query: sqlglot_exp.Expr) -> ClassSet:
        """The class of the (single) output column of a subquery, set operation included."""
        query = query.unnest() if isinstance(query, (sqlglot_exp.Subquery, sqlglot_exp.Paren)) else query
        scope = self._scopes.get(id(query))
        if scope is None:
            return ANY_CLASS
        return self._output(scope)

    def _output(self, scope: Scope) -> ClassSet:
        if _is_set_operation(scope):
            arms = [self._output(arm) for arm in scope.set_operation_scopes]
            return functools.reduce(_arms, arms)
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
        if isinstance(node, (sqlglot_exp.Alias, sqlglot_exp.Paren, sqlglot_exp.Neg)):
            return self._of(node.this, scope)
        if isinstance(node, sqlglot_exp.Distinct) and len(node.expressions) == 1:
            return self._of(node.expressions[0], scope)
        if isinstance(node, sqlglot_exp.Cast):
            return _of_data_type(node.to)
        if isinstance(node, sqlglot_exp.Null):
            return _NO_CLASS
        if isinstance(node, _BOOLEAN_NODES):
            return frozenset({_INT})
        if isinstance(node, sqlglot_exp.Literal):
            if node.is_string:
                return frozenset({_OTHER})
            text = node.name.lower()
            return frozenset({_REAL if "e" in text else _DEC if "." in text else _INT})
        if isinstance(node, sqlglot_exp.Column):
            return self._of_column(node, scope)
        if isinstance(node, (sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul, sqlglot_exp.Mod)):
            return _arithmetic(self._of(node.this, scope), self._of(node.expression, scope))
        if isinstance(node, sqlglot_exp.IntDiv):
            return frozenset({_INT})
        if isinstance(node, sqlglot_exp.Div):
            operands = _arithmetic(self._of(node.this, scope), self._of(node.expression, scope))
            return frozenset(_DEC if c == _INT else c for c in operands)
        if isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
            inner = self._scopes.get(id(node.unnest()))
            return ANY_CLASS if inner is None else self._output(inner)
        if isinstance(node, sqlglot_exp.Coalesce):
            arms = [node.this, *node.expressions]
        elif isinstance(node, sqlglot_exp.If):
            arms = [node.args.get("true"), node.args.get("false")]
        elif isinstance(node, sqlglot_exp.Case):
            arms = [*(branch.args.get("true") for branch in node.args.get("ifs") or ()), node.args.get("default")]
        elif isinstance(node, sqlglot_exp.Window):
            return ANY_CLASS
        elif isinstance(node, sqlglot_exp.AggFunc) and is_aggregate_call(node, self._aggregates, "mysql"):
            return self.of_aggregate(node)
        else:
            return ANY_CLASS
        result: Optional[ClassSet] = None
        for arm in arms:
            if arm is None:
                continue
            arm_class = self._of(arm, scope)
            result = arm_class if result is None else _arms(result, arm_class)
        return ANY_CLASS if result is None else result

    def _of_column(self, column: sqlglot_exp.Column, scope: Scope) -> ClassSet:
        sources = scope.sources
        name = column.name.lower()
        alias = column.table.lower()
        candidates = [source for key, source in sources.items() if key.lower() == alias] if alias else list(
            sources.values()
        )
        if len(candidates) != 1:  # outer (correlated) or ambiguous
            return ANY_CLASS
        source = candidates[0]
        if isinstance(source, sqlglot_exp.Table):
            data_type = self._column_type(source.name.lower(), name)
            if data_type is None:
                return ANY_CLASS
            parsed = sqlglot_exp.DataType.build(data_type, dialect="mysql")
            return _of_data_type(parsed)
        # A derived table or CTE: its output column of that name (the same position in every arm).
        first = source
        while _is_set_operation(first):
            first = first.set_operation_scopes[0]
        positions = [i for i, p in enumerate(first.expression.expressions) if p.alias_or_name.lower() == name]
        return self._of_derived_column(source, positions[0]) if len(positions) == 1 else ANY_CLASS

    def _of_derived_column(self, scope: Scope, position: int) -> ClassSet:
        if _is_set_operation(scope):
            return functools.reduce(_arms, [self._of_derived_column(arm, position) for arm in scope.set_operation_scopes])
        projections = scope.expression.expressions
        return self._of(projections[position], scope) if position < len(projections) else ANY_CLASS
