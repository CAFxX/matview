"""MySQL, MariaDB, and NewSQL-specific codegen helpers."""

from __future__ import annotations

from typing import AbstractSet, Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot.optimizer.scope import Scope, traverse_scope

from .._host import MixinHost
from ..aggregate_semantics import is_aggregate_call
from ..engines import (
    Dialect,
    EngineSubdialect,
    UnsupportedMaterializedViewError,
)
from ..logical_ir import SelectItem
from ..sql_frontend import (
    parse_sql_ast,
)
from ..sql_type_text import parse_type_text
from .comparison_class import NUMERIC_CLASSES, ClassSet, ComparisonClasses


_COMPARISON_NODES = (
    sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE,
)
_EQUALITY_TOKENS = frozenset({"=", "<=>", "<>", "!="})
_INEQUALITY_TOKENS = frozenset({"<", ">", "<=", ">="})
_COMPARISON_TOKENS = frozenset({"=", "<>", "!="}) | _INEQUALITY_TOKENS
_QUANTIFIERS = frozenset({"ANY", "SOME", "ALL"})


class _Predicate(NamedTuple):
    """Token indexes of one ``lhs [NOT] IN (..)`` / ``lhs <op> ANY|ALL (..)``."""

    node: sqlglot_exp.Expr
    first: int  # first token of lhs
    op: int  # first token of the operator
    open: int  # "(" of the subquery
    close: int
    true_when_empty: bool  # NOT IN and ALL are TRUE over no rows, IN and ANY FALSE


def _is_subquery_predicate(node: sqlglot_exp.Expr) -> bool:
    if isinstance(node, sqlglot_exp.In):
        return node.args.get("query") is not None
    return isinstance(node, _COMPARISON_NODES) and isinstance(node.expression, (sqlglot_exp.Any, sqlglot_exp.All))


def _null_filters_like_false(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` (an IN or ANY, never TRUE for a NULL left side) is only
    combined with AND/OR up to a WHERE, HAVING or ON, where the cached NULL or
    FALSE of the MariaDB defect select the same rows."""
    if isinstance(node.args.get("expression"), sqlglot_exp.All):
        return False
    child, parent = node, node.parent
    while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren)):
        child, parent = parent, parent.parent
    if isinstance(parent, sqlglot_exp.Join):
        return child.arg_key == "on"
    return isinstance(parent, (sqlglot_exp.Where, sqlglot_exp.Having))


# Operators MariaDB binds no tighter than IN: ``a BETWEEN b AND c IN (..)`` is
# ``a BETWEEN b AND (c IN (..))`` there, while the parser reads ``(a BETWEEN b AND c) IN (..)``.
_LOOSE_OPERATORS = (sqlglot_exp.Between, sqlglot_exp.Like, sqlglot_exp.ILike, sqlglot_exp.RegexpLike)
_MAX_NESTED_GUARDS = 6  # every level repeats the one inside it
_PROBE = "__mv_probe"
# No left side of a predicate reaches past these, once the predicate is found.
_PREDICATE_BOUNDARIES = {
    SQLGlotTokenType.COMMA, SQLGlotTokenType.SELECT, SQLGlotTokenType.FROM, SQLGlotTokenType.WHERE,
    SQLGlotTokenType.HAVING, SQLGlotTokenType.ON, SQLGlotTokenType.GROUP_BY, SQLGlotTokenType.ORDER_BY,
    SQLGlotTokenType.AND, SQLGlotTokenType.OR, SQLGlotTokenType.XOR, SQLGlotTokenType.WHEN,
    SQLGlotTokenType.THEN, SQLGlotTokenType.ELSE,
}


def _stands_as_condition(before: str, after: str) -> bool:
    """Whether the expression between ``before`` and ``after`` is (a boolean
    term of) a WHERE, HAVING or ON condition."""
    probe = _PROBE
    while probe in before or probe in after:  # a column of the view's own
        probe += "_"
    root = parse_sql_ast(f"{before} {probe} {after}", dialect=Dialect.MYSQL)
    child: sqlglot_exp.Expr = next(c for c in root.find_all(sqlglot_exp.Column) if c.name == probe)
    parent = child.parent
    while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren, sqlglot_exp.Not)):
        child, parent = parent, parent.parent
    return isinstance(parent, (sqlglot_exp.Where, sqlglot_exp.Having)) or (
        isinstance(parent, sqlglot_exp.Join) and parent.args.get("on") is child
    )


def _reads_as_parsed(node: sqlglot_exp.Expr, op: Any) -> bool:
    """Whether MariaDB groups the loose operator left of ``node`` as the parser
    does: LIKE and REGEXP before ``IN`` and the quantifiers, not ``NOT IN``."""
    return op.token_type != SQLGlotTokenType.NOT and not _loose_left_side(node, (sqlglot_exp.Between,))


def _loose_left_side(node: sqlglot_exp.Expr, operators: Tuple[type, ...]) -> bool:
    lhs = node.this
    while isinstance(lhs, (sqlglot_exp.Paren, sqlglot_exp.Not, sqlglot_exp.Escape)):
        lhs = lhs.this
    return isinstance(lhs, operators)


def _is_uncorrelated_scalar(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` is a subquery naming no outer relation. An unqualified
    column counts as its own."""
    while isinstance(node, sqlglot_exp.Paren):
        node = node.this
    if not isinstance(node, (sqlglot_exp.Subquery, sqlglot_exp.Query)):
        return False
    own = {s.alias_or_name.lower() for s in node.find_all(sqlglot_exp.Table, sqlglot_exp.Subquery)}
    return all(not c.table or c.table.lower() in own for c in node.find_all(sqlglot_exp.Column))


def _is_membership_equality(node: sqlglot_exp.Expr) -> bool:
    """``IN``, ``= ANY|SOME`` and ``<> ALL``: the comparisons whose answer is
    membership of the left side in the subquery (``NOT IN`` is a NOT around ``IN``)."""
    quantified = node.args.get("expression")
    return (
        isinstance(node, sqlglot_exp.In)
        or (isinstance(node, sqlglot_exp.EQ) and isinstance(quantified, sqlglot_exp.Any))
        or (isinstance(node, sqlglot_exp.NEQ) and isinstance(quantified, sqlglot_exp.All))
    )


def _stands_in_having(node: sqlglot_exp.Expr, block: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` is (a boolean term of) the HAVING condition of ``block``."""
    parent = node.parent
    while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Not, sqlglot_exp.Paren)):
        parent = parent.parent
    return isinstance(parent, sqlglot_exp.Having) and parent.parent is block


def _subquery_of(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
    """The subquery of a predicate `_is_subquery_predicate` accepted."""
    quantified = node.args.get("expression")
    return node.args["query"] if isinstance(node, sqlglot_exp.In) else quantified.this  # pyright: ignore[reportOptionalMemberAccess]  # an Any/All always wraps its subquery


def _shared_numeric_class(
    node: sqlglot_exp.Expr, call: sqlglot_exp.Expr, classes: ComparisonClasses
) -> ClassSet:
    """The numeric classes that ``call`` (a bare aggregate left side of the membership
    predicate ``node``) and the subquery's output may both be. SUM and AVG of a DISTINCT
    argument are answered correctly."""
    if isinstance(call, (sqlglot_exp.Sum, sqlglot_exp.Avg)) and isinstance(call.this, sqlglot_exp.Distinct):
        return frozenset()
    return classes.of_aggregate(call) & classes.of_output(_subquery_of(node)) & NUMERIC_CLASSES


def _refuse_aggregate_left_side(
    node: sqlglot_exp.Expr, aggregates: AbstractSet[str], classes: Optional[ComparisonClasses] = None
) -> None:
    """MariaDB (10.11 to 12.3) answers a subquery predicate wrongly in three ways when
    its left side holds an aggregate or window result of its own query block. The views
    that would hit one are refused. What passes here is a term of a HAVING, which
    `_mariadb_refusal` refuses next: for those terms this only picks the diagnostic.

    * The live query itself is wrong, depending on the plan: ``IN``, ``= ANY`` and
      their negations over a COUNT, MIN or MAX (COUNT(DISTINCT) too, over some joins), and any
      predicate over a MIN or MAX of a block without GROUP BY (read from an index).
    * The same four predicates over any other bare aggregate of a block with GROUP BY (SUM,
      AVG, STDDEV_*, VAR_*, BIT_*, not DISTINCT) when the subquery's output is of the same numeric class as the
      aggregate (exact decimal for SUM and AVG of integers or decimals, approximate for
      the statistics and for SUM of floats, integer for BIT_*): the plan caches the
      aggregate and finds no match, however the subquery produces the value. A left side
      wrapped in anything (``SUM(c) + 0``) or a different class is answered correctly.
      Checked only given ``classes`` (the column types of the base tables).
    * A cached trigger statement keeps results across executions that the guard
      cannot reach, outside the HAVING of the block (seen over a COUNT too)."""
    block = node.find_ancestor(sqlglot_exp.Select)
    own: List[sqlglot_exp.Expr] = []
    for call in node.this.walk():
        if not (isinstance(call, sqlglot_exp.Window) or is_aggregate_call(call, frozenset(aggregates), "mysql")):
            continue
        owner = call.find_ancestor(sqlglot_exp.Select)
        # An aggregate in a subquery without FROM belongs to the enclosing block.
        while owner is not None and owner is not block and not (owner.args.get("from_") or owner.args.get("from")):
            owner = owner.find_ancestor(sqlglot_exp.Select)
        if owner is block:
            own.append(call)
    if not own:
        return
    extremes = any(isinstance(call, (sqlglot_exp.Min, sqlglot_exp.Max)) for call in own)
    counted = any(isinstance(call, sqlglot_exp.Count) for call in own)
    bare = node.this.unnest()
    if _is_membership_equality(node) and (extremes or counted):
        why = "answers it wrongly for a COUNT, MIN or MAX on its left side"
    elif (
        classes is not None and _is_membership_equality(node) and block is not None and block.args.get("group")
        and any(bare is call for call in own) and not isinstance(bare, sqlglot_exp.Window)
        and (shared := _shared_numeric_class(node, bare, classes))
    ):
        why = (
            f"answers it wrongly for {bare.sql(dialect='mysql')!r} on its left side when the subquery "
            f"may yield the same type ({', '.join(sorted(c.value for c in shared))})"
        )
    elif extremes and block is not None and not block.args.get("group"):
        why = "answers it wrongly for a MIN or MAX on its left side without GROUP BY"
    elif not (block is not None and _stands_in_having(node, block)):
        why = "keeps the result for a window or aggregate on its left side across trigger executions"
    else:
        return
    raise UnsupportedMaterializedViewError(
        f"MariaDB {why}: {node.sql(dialect='mysql')!r}. Compute the left side in a derived table and test it in "
        "the outer WHERE: SELECT d.k FROM (SELECT k, SUM(c) AS s FROM t GROUP BY k) AS d WHERE d.s IN (SELECT ...). "
        "As a value or under a NOT the test of d.s is refused in turn, with its EXISTS form."
    )


_ORDERING_NODES = (sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE)


def _pins(node: sqlglot_exp.Expr) -> bool:
    """Whether MySQL can read ``node`` as the equality that makes a table ``const`` (read once, before
    the join, by a unique key): also ``x BETWEEN a AND a`` and, under a NOT, ``x <> a``."""
    if isinstance(node, (sqlglot_exp.EQ, sqlglot_exp.NullSafeEQ, sqlglot_exp.In)):
        return True
    if isinstance(node, sqlglot_exp.Between):
        return node.args["low"] == node.args["high"]
    return isinstance(node, sqlglot_exp.NEQ) and node.find_ancestor(sqlglot_exp.Not) is not None


class _Sources:
    """Which columns of a query vary from one scanned row to the next, by sqlglot's scopes.

    A column varies when every table it can belong to is a base table that the server may not read once
    before the join: a ``const`` table is one that an equality ties to a value, to a column of another
    const table or of a derived table (a unique-key lookup), or that ``USING``/``NATURAL JOIN`` ties.
    The columns of a derived table, CTE or table function never vary (they may hold one row), nor
    those of a table behind an equality with a constant or a subquery. An equality between columns of
    two scanned tables (a join) makes neither const. An unqualified column may belong to any table in
    reach: it varies only if all of them do."""

    def __init__(self, root: sqlglot_exp.Expr) -> None:
        self._scope_of_block: Dict[int, Scope] = {}
        self._sources: Dict[int, Dict[str, Any]] = {}  # id(scope) -> lower-cased alias -> Table or Scope
        scopes = traverse_scope(root)
        for scope in scopes:
            self._sources[id(scope)] = {alias.lower(): source for alias, source in scope.sources.items()}
            self._scope_of_block[id(scope.expression)] = scope
        self._const: Set[int] = set()  # id of each Table that may be const
        for scope in scopes:
            if any(j.args.get("using") or j.args.get("method") for j in scope.expression.args.get("joins") or ()):
                self._const.update(id(t) for t in self._sources[id(scope)].values() if isinstance(t, sqlglot_exp.Table))
        equalities = [n for n in root.walk() if _pins(n)]
        while any([self._tie(node) for node in equalities]):  # a table tied to a const table is const too
            pass

    def _scope_holding(self, node: sqlglot_exp.Expr) -> Optional[Scope]:
        # The block that holds ``node`` (sqlglot's own column lists leave out a name that is also an output alias).
        holder: Optional[sqlglot_exp.Expr] = node.parent
        while holder is not None and id(holder) not in self._scope_of_block:
            holder = holder.parent
        return self._scope_of_block.get(id(holder))

    def _candidates(self, column: sqlglot_exp.Column) -> List[Tuple[Scope, Any]]:
        """The (scope, source) pairs ``column`` may refer to; empty when it names none."""
        scope = self._scope_holding(column)
        found: List[Tuple[Scope, Any]] = []
        name = column.table.lower()
        while scope is not None:
            sources = self._sources[id(scope)]
            if name:
                if name in sources:
                    return [(scope, sources[name])]
            else:
                found.extend((scope, source) for source in sources.values())
            scope = scope.parent
        return found

    @staticmethod
    def _is_base_table(source: Any) -> bool:
        return isinstance(source, sqlglot_exp.Table) and isinstance(source.this, sqlglot_exp.Identifier)

    def _surely_scanned(self, source: Any) -> bool:
        return self._is_base_table(source) and id(source) not in self._const

    def _fixed(self, values: Sequence[sqlglot_exp.Expr], block: Optional[Scope]) -> bool:
        """Whether ``values`` are the same for every row the block scans: no column of a table of the
        block that is not const (a column of an enclosing block is fixed while the block runs). A
        subquery is a value too: evaluated once, or left to the engine."""
        return all(
            value.find(sqlglot_exp.Subquery, sqlglot_exp.Select) is not None
            or all(
                scope is not block or not self._surely_scanned(source)
                for column in value.find_all(sqlglot_exp.Column)
                for scope, source in self._candidates(column)
            )
            for value in values
        )

    def _tie(self, node: sqlglot_exp.Expr) -> bool:
        """Mark the tables of the side of an equality that the other side fixes; whether any was new."""
        if isinstance(node, sqlglot_exp.In):
            pairs = [(node.this, [*(node.expressions or ()), *([node.args["query"]] if node.args.get("query") else [])])]
        else:
            other = node.args["low"] if isinstance(node, sqlglot_exp.Between) else node.expression
            pairs = [(node.this, [other]), (other, [node.this])]
        block = self._scope_holding(node)
        changed = False
        for tied, others in pairs:
            if not self._fixed(others, block):
                continue
            for column in tied.find_all(sqlglot_exp.Column):
                for _, source in self._candidates(column):
                    if self._is_base_table(source) and id(source) not in self._const:
                        self._const.add(id(source))
                        changed = True
        return changed

    def classify(self, lhs: sqlglot_exp.Expr) -> Tuple[bool, bool]:
        """(some column of ``lhs`` varies, some column of ``lhs`` is bound to a table outside it). A
        column of a table local to a subquery of ``lhs`` is neither: that subquery is read once."""
        varies = bound = False
        for column in lhs.find_all(sqlglot_exp.Column):
            candidates = self._candidates(column)
            outside = [source for scope, source in candidates if not _inside(scope.expression, lhs)]
            if candidates and not outside:
                continue
            bound = True
            varies = varies or (bool(candidates) and all(self._surely_scanned(source) for source in outside))
        return varies, bound


def _inside(node: sqlglot_exp.Expr, ancestor: sqlglot_exp.Expr) -> bool:
    current: Optional[sqlglot_exp.Expr] = node
    while current is not None and current is not ancestor:
        current = current.parent
    return current is ancestor


def _filter_context(node: sqlglot_exp.Expr) -> Optional[Tuple[int, bool]]:
    """(NOTs between ``node`` and the condition it is a boolean term of, whether that is a HAVING) for a WHERE,
    JOIN .. ON or HAVING condition; None if ``node`` is no such term (inside IS, CASE, IF, a comparison.. it is
    evaluated as written)."""
    negations = 0
    child, parent = node, node.parent
    while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Not, sqlglot_exp.Paren)):
        negations += isinstance(parent, sqlglot_exp.Not)
        child, parent = parent, parent.parent
    if isinstance(parent, sqlglot_exp.Where) or (isinstance(parent, sqlglot_exp.Join) and parent.args.get("on") is child):
        return negations, False
    if isinstance(parent, sqlglot_exp.Having):
        return negations, True
    return None


def _negations_up_to_filter(node: sqlglot_exp.Expr) -> Optional[int]:
    """How many NOTs separate ``node`` from the WHERE or JOIN .. ON it is a boolean term of; None if it
    is not one (a HAVING included: MySQL answers it afresh)."""
    context = _filter_context(node)
    return context[0] if context is not None and not context[1] else None


def _is_filter_term(node: sqlglot_exp.Expr) -> bool:
    """Whether only AND, OR and parentheses stand between ``node`` and the WHERE or JOIN .. ON of its own SELECT
    (the WHERE of an aggregate's FILTER is none: it becomes a CASE)."""
    child, parent = node, node.parent
    while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren)):
        child, parent = parent, parent.parent
    if isinstance(parent, sqlglot_exp.Where):
        return isinstance(parent.parent, sqlglot_exp.Select)
    return isinstance(parent, sqlglot_exp.Join) and child.arg_key == "on"


def _stacked_nots(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` is the operand of a NOT that is the operand of a NOT (parentheses between them allowed)."""
    nots, parent = 0, node.parent
    while isinstance(parent, (sqlglot_exp.Paren, sqlglot_exp.Not)):
        nots += isinstance(parent, sqlglot_exp.Not)
        parent = parent.parent
    return nots >= 2


def _quantifier_all(node: sqlglot_exp.Expr, operators: Tuple[type, ...]) -> Optional[bool]:
    """For ``lhs <op> ALL|ANY|SOME (subquery)`` with ``op`` of ``operators``: whether the quantifier is ALL; None
    for any other node."""
    if not isinstance(node, operators):
        return None
    right = node.expression
    if isinstance(right, (sqlglot_exp.Any, sqlglot_exp.All)):
        return isinstance(right, sqlglot_exp.All)
    # sqlglot reads ``ALL ((SELECT ..))`` as a call of a function named ALL.
    if isinstance(right, sqlglot_exp.Anonymous) and str(right.this).upper() in _QUANTIFIERS:
        return str(right.this).upper() == "ALL"
    return None


# (universal, NOTs above the predicate mod 2) -> the EXISTS form that keeps the rows the filter keeps, and the test of
# the comparison of the left side with a subquery value: UNKNOWN filters like FALSE under an even number of NOTs.
_EXISTS_FORMS = {
    (True, 0): ("NOT EXISTS", "IS NOT TRUE"), (True, 1): ("NOT EXISTS", "IS FALSE"),
    (False, 0): ("EXISTS", "IS TRUE"), (False, 1): ("EXISTS", "IS NOT FALSE"),
}
_COMPARISON_SYMBOLS = {
    sqlglot_exp.EQ: "=", sqlglot_exp.NEQ: "<>", sqlglot_exp.GT: ">", sqlglot_exp.GTE: ">=", sqlglot_exp.LT: "<",
    sqlglot_exp.LTE: "<=",
}
_REMEDY_TAIL = (
    "Qualify every column of a (a row value is compared as a row), and give t an alias a does not use. A subquery "
    "with an aggregate, GROUP BY, HAVING, DISTINCT, LIMIT or UNION goes into a derived table, its column named c "
    "(replace (SELECT c FROM t WHERE p) by (SELECT c FROM (<subquery>) AS t)). MariaDB cannot read an outer column "
    "inside a derived table: if such a subquery does, there is no rewrite. The rewrite answers like the predicate when "
    "a and c have the same data type and collation: for mixed types the server converts them differently in IN, ANY "
    "and ALL than in a comparison. MariaDB also answers some of them wrongly in the live view (a negated one, where "
    "an equality with a scalar subquery fixes a), so compare the two answers first."
)


def _mariadb_remedy(node: sqlglot_exp.Expr, operator: str, universal: bool) -> str:
    """How to write the quantified comparison ``node`` without the quantifier, keeping its answer (NULLs and an
    empty subquery included): as a boolean term of a WHERE, ON or HAVING, or as a value (select list, IF, CASE)."""
    quantifier = "ALL" if universal else "ANY"
    context = _filter_context(node)
    if context is None:
        decided, other = ("IS FALSE", "0") if universal else ("IS TRUE", "1")
        undecided = "1" if universal else "0"
        return (
            f"Write the value as CASE WHEN EXISTS, with its three outcomes: a {operator} {quantifier} (SELECT c FROM t WHERE p) becomes "
            f"CASE WHEN EXISTS (SELECT 1 FROM t WHERE (p) AND (a {operator} c) {decided}) THEN {other} WHEN EXISTS "
            f"(SELECT 1 FROM t WHERE (p) AND (a {operator} c) IS NULL) THEN NULL ELSE {undecided} END. {_REMEDY_TAIL}"
        )
    form, test = _EXISTS_FORMS[(universal, context[0] % 2)]
    return (
        f"Write the condition with NOT EXISTS or EXISTS (as a boolean term of a WHERE, ON or HAVING), which keeps the same "
        f"rows: the predicate a {operator} {quantifier} (SELECT c FROM t WHERE p) (an IN is = ANY, a NOT IN has a NOT around "
        f"it; keep every NOT in place) becomes {form} (SELECT 1 FROM t WHERE (p) AND (a {operator} c) {test}). "
        f"{_REMEDY_TAIL}"
    )


def _derived_step(node: sqlglot_exp.Expr) -> str:
    """For a left side holding an aggregate or window result, which the WHERE of a subquery cannot read: what to do
    before the rewrite of `_mariadb_remedy`; "" for any other left side."""
    if node.this.find(sqlglot_exp.AggFunc, sqlglot_exp.Window) is None:
        return ""
    return (
        "First compute the left side in a derived table and test its column outside it: FROM (SELECT k, SUM(c) AS s "
        "FROM t GROUP BY k) AS d, where a is d.s and a HAVING condition becomes the WHERE condition. "
    )


def _mariadb_refusal(node: sqlglot_exp.Expr) -> Optional[str]:
    """The refusal for a quantified comparison MariaDB (10.11 to 12.3) answers from an earlier execution of a cached
    trigger statement or wrongly even in the live view, or None. An allow-list, so that what it admits was measured
    exact: an IN or ANY that is a filter term (`_is_filter_term`) with no subquery in its left side. (A scalar
    subquery there is a constant of the statement, and its answer is kept; a correlated one was measured exact, but
    telling them apart needs name resolution.) Every other subquery predicate is refused: every
    ALL, and every IN and ANY under a NOT, IS, function, IF, CASE, COALESCE or comparison, in a select list, GROUP BY,
    ORDER BY, HAVING, window or scalar subquery value. Neither what ties the left side to a constant nor how the value
    is used afterwards is looked at: the server replaces the left side by a constant an equality of the query gives it
    (also through derived tables, CTEs, USING, scalar subqueries), and the text of a query cannot show reliably where."""
    universal = _quantifier_all(node, _COMPARISON_NODES)
    if universal is None and not _is_subquery_predicate(node):
        return None
    filtering = not universal and _is_filter_term(node)
    subquery_left = node.this.find(sqlglot_exp.Query) is not None
    if filtering and not subquery_left:
        return None
    shown = node.sql(dialect="mysql")
    if _stacked_nots(node):
        return (
            f"MariaDB misreads the NOT applied to a NOT around {shown!r} and may keep its answer across trigger "
            f"executions, so the view would go stale. Remove the pair of NOTs (NOT NOT p is p)."
        )
    operator = "=" if universal is None else _COMPARISON_SYMBOLS[type(node)]
    if filtering:
        return (
            f"MariaDB keeps the answer of {shown!r} across trigger executions when its left side is a constant of "
            f"the statement, as an uncorrelated scalar subquery is, so the view would go stale; a subquery there is "
            f"refused whether or not it is correlated. Compute an uncorrelated one in a derived table: "
            f"FROM .. CROSS JOIN (SELECT (SELECT ..) AS m) AS d, then WHERE d.m "
            f"{'IN' if universal is None else operator + ' ANY'} (SELECT ..). A correlated one cannot move there. "
            f"{_mariadb_remedy(node, operator, False)}"
        )
    context = _filter_context(node)
    step = _derived_step(node)
    if step and not universal and context is not None and context[1] and context[0] % 2 == 0:
        remedy = (
            "Compute the left side in a derived table and test it in the outer WHERE, the predicate as written: "
            "SELECT d.k FROM (SELECT k, SUM(c) AS s FROM t GROUP BY k) AS d WHERE d.s IN (SELECT ..)."
        )
    else:
        remedy = step + _mariadb_remedy(node, operator, bool(universal))
    return (
        f"MariaDB keeps the answer of {shown!r} across trigger executions whenever it replaces the left side by a "
        f"constant, which it does for the left side an equality of the query fixes, and the text of a query cannot "
        f"show where that happens, so the view would go stale. Only an IN or ANY that stands, combined by AND and OR "
        f"alone, in the WHERE or JOIN .. ON of its SELECT is answered afresh. {remedy}"
    )


def _fresh_refresh_position(node: sqlglot_exp.Expr) -> Optional[str]:
    """Where the subquery predicate ``node`` stands in its SELECT for the fresh refresh: "WHERE", "ON" or
    "select list" (of a SELECT with a FROM), at any depth of expression (NOT, IS, IF, CASE, a comparison, a
    call); None for every other position (HAVING, GROUP BY, ORDER BY, a window, FILTER, the select list of
    a SELECT without FROM), and for any predicate inside such a position of an enclosing SELECT or in a
    SELECT with a HAVING (which may read it through an alias)."""
    found: Optional[str] = None
    child, parent = node, node.parent
    while parent is not None:
        if isinstance(parent, (sqlglot_exp.Having, sqlglot_exp.Group, sqlglot_exp.Order, sqlglot_exp.Window, sqlglot_exp.Filter)):
            return None
        if isinstance(parent, sqlglot_exp.Select):
            if parent.args.get("having"):
                return None
            if found is None:
                # A select list of a SELECT without FROM, `(SELECT p)`, is no place measured exact: the server
                # answers a negated predicate there wrongly, and differently in an INSERT .. SELECT.
                from_clause = parent.args.get("from_") or parent.args.get("from")
                if from_clause is None or not any(child is item for item in parent.expressions):
                    return None
                found = "select list"
        elif found is None and isinstance(parent, sqlglot_exp.Where):
            found = "WHERE"
        elif found is None and isinstance(parent, sqlglot_exp.Join) and parent.args.get("on") is child:
            found = "ON"
        child, parent = parent, parent.parent
    return found


def _mariadb_fresh_refusal(node: sqlglot_exp.Expr, reason: str) -> Optional[str]:
    """The refusal of the subquery predicate ``node`` (refused by `_mariadb_refusal` for ``reason``) when the
    view is refreshed by the original query prepared afresh at every firing (MariaDB 11.8, 12.3), or None.

    An allow-list of what that refresh measured equal to the live view, after every write, rollback and
    multi-row statement of the differential corpora: a predicate in the WHERE, a JOIN .. ON or the select
    list of a SELECT without HAVING (nested in derived tables, CTEs, set operations and subqueries alike),
    whose subquery has no window function. The refresh then runs the original text unmodified, parsed
    anew, as a read of the live view does; what remains are the places where the server answers an
    INSERT .. SELECT differently from the SELECT: a HAVING (a column a constant of the HAVING fixes) and a
    window function in the subquery (FIRST_VALUE under IN and ANY), measured diverging and refused with
    every position not measured (GROUP BY, ORDER BY, a window, FILTER)."""
    position = _fresh_refresh_position(node)
    subquery = _subquery_of(node) if _is_subquery_predicate(node) else node.expression
    if position is not None and not any(isinstance(inner, sqlglot_exp.Window) for inner in subquery.walk()):
        return None
    where = (
        "a window function in its subquery" if position is not None
        else "its position (only the WHERE, JOIN .. ON and select list of a SELECT without HAVING are)"
    )
    return (
        f"{reason} (MariaDB 11.8 and 12.3 refresh such a view by the original query prepared afresh at every "
        f"write, which is not measured exact for this predicate: {where}.)"
    )


# MariaDB series on which the full refresh re-prepares its query at every trigger firing (the
# refresh reads into a temporary table created afresh, and a changed table definition makes the
# server parse the statement again: MDEV-5816, 11.2 and later) and on which that refresh measured
# exact (`_mariadb_fresh_refusal`). An allow-list: a series joins after its own native run.
# 10.11 keeps the statement it parsed first, whatever the table, and keeps its refusals.
MARIADB_FRESH_REFRESH_SERIES = frozenset({(11, 8), (12, 3)})


def mariadb_fresh_refresh_series(version: Tuple[int, ...]) -> bool:
    """Whether the MariaDB server ``version`` (major, minor, ...) is of a series that re-prepares
    the fresh refresh (`MARIADB_FRESH_REFRESH_SERIES`)."""
    return tuple(version[:2]) in MARIADB_FRESH_REFRESH_SERIES


def needs_mariadb_fresh_refresh(sql: str) -> bool:
    """Whether the view ``sql`` has a subquery predicate MariaDB answers from an earlier execution of
    a cached trigger statement (`_mariadb_refusal`): its full refresh must be prepared afresh."""
    return any(_mariadb_refusal(node) is not None for node in parse_sql_ast(sql, dialect=Dialect.MYSQL).walk())


def refuse_stale_quantified_comparisons(sql: str, mariadb: bool = False, fresh_refresh: bool = False) -> None:
    """Refuse a view with a quantified comparison the server answers from an earlier trigger execution.

    MySQL (measured on 8.4 and 9.7) rewrites ``lhs <|<=|>|>= ALL (subquery)`` (and a negated ``ANY``)
    in a WHERE or JOIN .. ON condition into a ``MAX``/``MIN`` comparison. When ``lhs`` reads only
    ``const`` tables (a one-row derived table or CTE, a table read by a unique key) it folds the
    condition once and keeps one fact, whether the subquery had rows, across the executions of a cached
    trigger statement, so the stored view goes stale. Not affected: the opposite polarity, a literal or
    uncorrelated scalar subquery or column of a scanned table on the left, and the comparison as a value
    (select list, HAVING, GROUP BY, ORDER BY, inside IS, CASE or IF). Where the text cannot show that a
    table is scanned (a derived table may hold one row) the view is refused. A one-row MyISAM or MEMORY
    table is const too, and the text cannot show that either (TODO.md).

    MariaDB (10.11 to 12.3) replaces the left side by the constant an equality of the query gives it, and keeps
    the answer across executions too, in every position but an IN or ANY filter term. Which equalities it takes
    (through derived tables, CTEs, USING, scalar subqueries) the text of a query cannot show, and every attempt
    to follow them, or to list the positions that go stale, leaked: there only those filter terms are admitted
    (`_mariadb_refusal`).

    Rewriting the left side to be non-constant is no way out: it changes the answer inside a semijoin."""
    root = parse_sql_ast(sql, dialect=Dialect.MYSQL)
    if mariadb:
        for node in root.walk():
            reason = _mariadb_refusal(node)
            if reason is not None and fresh_refresh:
                reason = _mariadb_fresh_refusal(node, reason)
            if reason is not None:
                raise UnsupportedMaterializedViewError(reason)
        return
    sources: Optional[_Sources] = None
    bare_null_safe: Optional[bool] = None
    for node in root.walk():
        universal = _quantifier_all(node, _ORDERING_NODES)
        if universal is None:
            continue
        # The server groups ``a = b > ALL (..)`` from the left, the parser does not.
        term, left_sides = node, [node.this]
        while True:
            parent, operand = term.parent, term
            # sqlglot puts parentheses of its own after ``<=>``.
            if isinstance(parent, sqlglot_exp.Paren) and isinstance(parent.parent, sqlglot_exp.NullSafeEQ):
                if bare_null_safe is None:
                    toks = sqlglot.tokenize(sql, read="mysql")
                    bare_null_safe = any(a.text == "<=>" and b.text != "(" for a, b in zip(toks, toks[1:]))
                if bare_null_safe:
                    parent, operand = parent.parent, parent
            if not isinstance(parent, (sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.NullSafeEQ)) or operand is not parent.expression:
                break
            term = parent
            left_sides.append(parent.this)
        negations = _negations_up_to_filter(term)  # None: no WHERE or ON term (a HAVING included, MySQL answers it afresh)
        if negations is None or universal != (negations % 2 == 0):
            continue
        if sources is None:
            try:
                sources = _Sources(root)
            except sqlglot.errors.SqlglotError:  # a query sqlglot cannot scope: no table is surely scanned
                sources = None
        read = [(False, True)] if sources is None else [sources.classify(lhs) for lhs in left_sides]
        if any(varies for varies, _ in read) or not any(bound for _, bound in read):
            continue
        operator = _COMPARISON_SYMBOLS[type(node)]
        written = f"a {operator} ALL (SELECT c FROM t WHERE p)" if universal else f"NOT (a {operator} ANY (SELECT c FROM t WHERE p))"
        kept = "IS NOT TRUE" if universal else "IS NOT FALSE"
        raise UnsupportedMaterializedViewError(
            f"MySQL keeps the answer of {term.sql(dialect='mysql')!r} across trigger "
            f"executions, so the view would go stale. Write the condition with NOT EXISTS, which keeps the same rows "
            f"(NULLs and an empty subquery included):{written} becomes NOT EXISTS (SELECT 1 FROM t WHERE (p) AND "
            f"(a {operator} c) {kept}). Qualify every column of a, and give t an alias a does not use. A subquery with "
            f"an aggregate, GROUP BY, HAVING, DISTINCT, LIMIT or UNION goes into a derived table, its column named c: "
            f"NOT EXISTS (SELECT 1 FROM (<subquery>) AS q WHERE (a {operator} q.c) {kept}). Remove any NOT applied to "
            f"another NOT around the condition: the server misreads that even in the live view."
        )


def refuse_mariadb_aggregate_left_sides(
    sql: str, aggregates: AbstractSet[str], column_type: Callable[[str, str], Optional[str]]
) -> None:
    """Refuse a view whose subquery predicate has a left side MariaDB gets wrong
    (see `_refuse_aggregate_left_side`), whatever strategy would maintain it: the
    live view is wrong even where the maintenance code never evaluates the predicate.
    ``column_type(table, column)`` is the declared type of a base-table column."""
    root = parse_sql_ast(sql, dialect=Dialect.MYSQL)
    classes = ComparisonClasses(root, column_type, aggregates)
    for node in root.walk():
        if _is_subquery_predicate(node):
            _refuse_aggregate_left_side(node, aggregates, classes)


def guard_mariadb_in_subqueries(sql: str, aggregates: AbstractSet[str] = frozenset()) -> str:
    """Keep a NULL left side away from MariaDB's ``[NOT] IN (subquery)`` and
    quantified comparisons.

    MariaDB (seen on 10.11, 11.4 and 11.8) remembers the result an
    uncorrelated subquery predicate gave for an all-NULL left side and reuses
    it in every later execution of the same cached trigger statement, whatever
    the subquery returns by then. Such a predicate is evaluated here only for a
    left side that is not all NULL; for an all-NULL one SQL leaves just two
    answers, NULL if the subquery has rows and the predicate's value over no
    rows otherwise. The text outside the predicate is untouched. Predicates
    that cannot be located in it, or that MariaDB answers or reads differently,
    are refused. ``aggregates`` names the catalog's user-defined aggregates."""
    root = parse_sql_ast(sql, dialect=Dialect.MYSQL)
    found_predicates = [n for n in root.walk() if _is_subquery_predicate(n)]
    wanted = [n for n in found_predicates if not _null_filters_like_false(n)]
    for node in found_predicates:
        _refuse_aggregate_left_side(node, aggregates)
        if node in wanted and _is_uncorrelated_scalar(node.this):
            raise UnsupportedMaterializedViewError(
                f"MariaDB keeps the value of the uncorrelated subquery left of {node.sql(dialect='mysql')!r} "
                "across trigger executions. Compute it in a derived table instead: FROM ... CROSS JOIN "
                "(SELECT (SELECT ...) AS m) AS d, then WHERE d.m IN (SELECT ...). A correlated subquery must "
                "qualify the outer column it reads."
            )
    loose = [n for n in found_predicates if _loose_left_side(n, _LOOSE_OPERATORS)]
    if not wanted and not loose:
        return sql
    toks = sqlglot.tokenize(sql, read="mysql")
    close_of: Dict[int, int] = {}
    stack: List[int] = []
    for i, tok in enumerate(toks):
        if tok.token_type == SQLGlotTokenType.L_PAREN:
            stack.append(i)
        elif tok.token_type == SQLGlotTokenType.R_PAREN and stack:
            close_of[stack.pop()] = i

    def locate(op: int, open_: int) -> Optional[Tuple[sqlglot_exp.Expr, int]]:
        """The longest text ending at ``open_``'s ")" that parses to a subquery predicate."""
        found: Optional[Tuple[sqlglot_exp.Expr, int]] = None
        depth = 0
        for first in range(op - 1, -1, -1):
            depth += {SQLGlotTokenType.R_PAREN: 1, SQLGlotTokenType.L_PAREN: -1}.get(toks[first].token_type, 0)
            if depth < 0 or (depth == 0 and found is not None and toks[first].token_type in _PREDICATE_BOUNDARIES):
                break
            if depth:
                continue
            try:
                node = parse_sql_ast(sql[toks[first].start : toks[close_of[open_]].end + 1], dialect=Dialect.MYSQL)
            except sqlglot.errors.SqlglotError:
                continue
            if toks[op].token_type == SQLGlotTokenType.NOT and isinstance(node, sqlglot_exp.Not):
                node = node.this
            if node in found_predicates:
                found = (node, first)
        return found

    predicates: List[_Predicate] = []
    for i, tok in enumerate(toks):
        if i == 0 or i + 1 not in close_of:
            continue
        word = tok.text.upper()
        if tok.token_type == SQLGlotTokenType.IN:
            if toks[i + 2].token_type not in (SQLGlotTokenType.SELECT, SQLGlotTokenType.WITH, SQLGlotTokenType.L_PAREN):
                continue  # a value list
            op = i - 1 if toks[i - 1].token_type == SQLGlotTokenType.NOT else i
            true_when_empty = op != i
        elif word in _QUANTIFIERS and toks[i - 1].text in _COMPARISON_TOKENS:
            op, true_when_empty = i - 1, word == "ALL"
        else:
            continue
        found = locate(op, i + 1)
        if found is not None:
            predicates.append(_Predicate(found[0], found[1], op, i + 1, close_of[i + 1], true_when_empty))

    def parenthesized_left_side(p: _Predicate) -> bool:
        return close_of.get(p.first) == p.op - 1

    for node in loose:
        located = [p for p in predicates if p.node == node]
        if not located or not all(parenthesized_left_side(p) or _reads_as_parsed(node, toks[p.op]) for p in located):
            raise UnsupportedMaterializedViewError(
                f"MariaDB may read the operands of {node.sql(dialect='mysql')!r} differently: it binds "
                "BETWEEN no tighter than IN, and LIKE and REGEXP no tighter than NOT IN. Parenthesize to "
                "say which you mean: (a BETWEEN b AND c) IN (SELECT ...), or a BETWEEN b AND (c IN (SELECT ...))."
            )
    for p in predicates:
        if p.first and toks[p.op].text in _INEQUALITY_TOKENS and toks[p.first - 1].text in _EQUALITY_TOKENS:
            raise UnsupportedMaterializedViewError(
                f"MariaDB applies the equality before {p.node.sql(dialect='mysql')!r} first. Parenthesize "
                "to say which you mean: (a = b) < ALL (SELECT ...), or a = (b < ALL (SELECT ...))."
            )
    if any(all(p.node != node for p in predicates) for node in wanted):
        raise UnsupportedMaterializedViewError(
            "MariaDB caches the result of an IN/ANY/ALL subquery for a NULL left side across trigger "
            "executions, and this view's predicate could not be located to guard it. Write it as a "
            "correlated [NOT] EXISTS (SELECT 1 FROM ... WHERE ...) instead."
        )
    predicates = [p for p in predicates if p.node in wanted]
    if any(sum(q.first <= p.first and p.close <= q.close for q in predicates) > _MAX_NESTED_GUARDS for p in predicates):
        raise UnsupportedMaterializedViewError(
            f"IN/ANY/ALL subqueries are nested more than {_MAX_NESTED_GUARDS} deep: compute inner levels "
            "in correlated [NOT] EXISTS (SELECT 1 FROM ... WHERE ...) instead."
        )

    def render(first: int, last: int) -> str:
        """Tokens ``first..last`` with every predicate inside them guarded."""
        out: List[str] = []
        cursor = toks[first].start
        inside = [p for p in predicates if first <= p.first and p.close <= last]
        for p in sorted(inside, key=lambda p: (p.first, -p.close)):
            if toks[p.first].start < cursor:
                continue  # nested in the predicate just rendered
            out.append(sql[cursor : toks[p.first].start])
            out.append(guard(p))
            cursor = toks[p.close].end + 1
        out.append(sql[cursor : toks[last].end + 1])
        return "".join(out)

    def row_items(p: _Predicate) -> List[str]:
        """The left side's values: the members of a row ``(a, b)`` / ``ROW(a, b)``, else itself."""
        lhs = p.node.this
        while isinstance(lhs, sqlglot_exp.Paren):
            lhs = lhs.this
        if not (isinstance(lhs, sqlglot_exp.Tuple) or (isinstance(lhs, sqlglot_exp.Anonymous) and lhs.name.upper() == "ROW")):
            return [render(p.first, p.op - 1)]
        for open_ in range(p.first, p.op):
            if open_ not in close_of:
                continue
            cuts, depth = [open_], 0
            for i in range(open_ + 1, close_of[open_]):
                depth += {SQLGlotTokenType.L_PAREN: 1, SQLGlotTokenType.R_PAREN: -1}.get(toks[i].token_type, 0)
                if depth == 0 and toks[i].token_type == SQLGlotTokenType.COMMA:
                    cuts.append(i)
            if len(cuts) > 1:
                cuts.append(close_of[open_])
                return [render(a + 1, b - 1) for a, b in zip(cuts, cuts[1:])]
        raise AssertionError(f"row value without members: {sql[toks[p.first].start : toks[p.op - 1].end + 1]!r}")

    def guard(p: _Predicate) -> str:
        all_null = " AND ".join(f"({item}) IS NULL" for item in row_items(p))
        subquery = render(p.open, p.close)
        predicate = render(p.first, p.op - 1) + sql[toks[p.op - 1].end + 1 : toks[p.open].start] + subquery
        if isinstance(p.node.args.get("expression"), (sqlglot_exp.Any, sqlglot_exp.All)) and _stands_as_condition(
            sql[: toks[p.first].start], sql[toks[p.close].end + 1 :]
        ):
            # The same three-valued answer, with the predicate left in a condition. A
            # CASE would hide it from MariaDB's rewrite of `x > ALL (subquery)` to a
            # lookup of the subquery's MIN/MAX (a scan of x per row of the subquery
            # instead), and from its correct answer for a quantifier over EXCEPT or
            # INTERSECT, which inside any other expression may be NULL for TRUE (ALL)
            # or FALSE (ANY).
            null_lhs = f"(NOT EXISTS {subquery} OR NULL)" if p.true_when_empty else f"(EXISTS {subquery} AND NULL)"
            return f"(({all_null} AND {null_lhs}) OR (NOT ({all_null}) AND {predicate}))"
        return (
            f"(CASE WHEN {all_null} THEN IF(EXISTS {subquery}, NULL, {int(p.true_when_empty)}) "
            f"ELSE {predicate} END)"
        )

    return render(0, len(toks) - 1)


class MySQLDialectMixin(MixinHost):
    # MariaDB's NOT_FIXED_DEC: a DOUBLE result without a fixed number of
    # decimals. Rounding such a value to 31 decimals is *not* an identity in
    # MariaDB (ROUND(3.3323552986941074, 31) = 3.332355298694107).
    MARIADB_NOT_FIXED_DEC = 31
    # The result decimals cannot be derived from the argument.
    MARIADB_UNKNOWN_DEC = -1

    def _mariadb_statistical_result_scale(self, item: SelectItem) -> int:
        """Return the fixed decimals of MariaDB's native VAR/STDDEV result for `item`.

        MariaDB derives exact-input scale from argument scale plus the session's
        div_precision_increment (capped at 30) and fixes the DOUBLE result to
        that many decimals; the text protocol rounds the value to them.
        Capture that setting during engine detection: CREATE VIEW rejects
        system-variable references. `FLOAT(M,D)`/`DOUBLE(M,D)` inputs fix
        D + 4 decimals. Plain approximate inputs return `MARIADB_NOT_FIXED_DEC`
        (no rounding), and arguments whose family cannot be derived return
        `MARIADB_UNKNOWN_DEC` (the planner reports a limitation instead of
        guessing).
        """
        source = self._lookup_source_col_def(item.arg_expr) if item.arg_expr else None
        source_type = source.data_type.strip().upper() if source else ""
        src_tt = parse_type_text(source_type, Dialect.MYSQL) if source_type else None
        src_words = set(src_tt.head_words) if src_tt is not None else set()

        if src_words & {"DECIMAL", "NUMERIC", "DEC", "FIXED"}:
            precision_scale = self._numeric_precision_scale_from_type(source_type)
            scale = precision_scale[1] if precision_scale else 0
            return min(30, scale + self.engine_version.mariadb_div_precision_increment)

        if src_words & {"TINYINT", "SMALLINT", "MEDIUMINT", "INTEGER", "INT", "BIGINT", "SERIAL"}:
            return min(30, self.engine_version.mariadb_div_precision_increment)

        if src_tt is not None and (src_words & {"FLOAT", "DOUBLE", "REAL"}):
            if src_tt.params is not None and len(src_tt.params) == 2 and src_tt.params_are_ints:
                scale_d = src_tt.param_int(1)
                if scale_d is not None:
                    return min(scale_d + 4, self.MARIADB_NOT_FIXED_DEC)
            return self.MARIADB_NOT_FIXED_DEC

        exact_type = self._exact_numeric_precision_scale(item.arg_expr or "")
        if exact_type is not None:
            return min(30, exact_type[1] + self.engine_version.mariadb_div_precision_increment)
        inferred = self._infer_ast_expr_storage_type(item.arg_expr) if item.arg_expr else None
        inf_tt = parse_type_text(inferred, Dialect.MYSQL) if inferred is not None else None
        if (
            inf_tt is not None
            and inf_tt.plain_head
            and inf_tt.params is None
            and not inf_tt.modifiers
            and not inf_tt.array_dims
            and inf_tt.collation is None
            and inf_tt.head_words in (("DOUBLE",), ("DOUBLE", "PRECISION"), ("FLOAT",), ("REAL",))
        ):
            return self.MARIADB_NOT_FIXED_DEC
        return self.MARIADB_UNKNOWN_DEC

    def _mariadb_statistic_reader_expr(self, alias: str, scale: int) -> str:
        """The reader's expression for a MariaDB VAR/STDDEV column with ``scale`` fixed decimals.

        MariaDB returns such a statistic as a double whose DOUBLE(M, D) type prints it with D decimals: the
        wire value is the stored double printed correctly rounded. The backing column has the engine's own
        bound DOUBLE(M, D) type, so reading it as is prints the live view's text. ROUND(col, D) is not
        that: it rounds half away from zero in decimal arithmetic, which differs from the print at ties
        (STDDEV_SAMP of DECIMAL(12,3) values +-99999999: 141421354.8230959 live, 141421354.823096 rounded).
        Without a connection there is no bound type, the backing column is a plain DOUBLE that prints
        every digit, and ROUND is the nearest reader (still different at ties)."""
        bound = self._bound_output_type(alias)
        tt = parse_type_text(bound, self.dialect) if bound else None
        if tt is not None and tt.head_words == ("DOUBLE",) and tt.params is not None and tt.param_int(1) is not None:
            return self._q(alias)
        return f"ROUND({self._q(alias)}, {scale})"

    def _mariadb_unreproducible_statistics(self, reader_view_ddl: str) -> List[str]:
        """VAR/STDDEV calls whose MariaDB result the plan cannot reproduce exactly.

        MariaDB fixes the decimals of VAR/STDDEV over exact (integer/DECIMAL) or
        FLOAT(M,D) arguments and rounds the result to them on output; those
        decimals then propagate through any enclosing expression, CTE, derived
        table, UNION branch or join, and window VAR/STDDEV accumulate in a
        row-order-dependent way. Every call node in the view's AST is checked
        by its position, never by its text:
        - window calls are never reproducible;
        - calls over approximate arguments (no fixed decimals) are exact
          wherever they appear (native recomputation);
        - a fixed-decimal call is reproducible only when that very node is a
          whole top-level select item of a single query whose compiled reader
          column is the stored bound DOUBLE(M, D) column read as is (offline: ROUND(col, D), see
          _mariadb_statistic_reader_expr). Any other occurrence is
          refused, including another copy of the same call text (e.g.
          `VARIANCE(x) + 0` next to a projected `VARIANCE(x)`) and any use in
          HAVING: string conversions there (CAST(VARIANCE(x) AS CHAR),
          CONCAT(STD(x), '')) observe the fixed decimals too.
        Returns the offending call texts (empty when the plan is exact).
        """
        from ..sql_frontend import _parse_single_agg_expr

        stat_classes = (
            sqlglot_exp.Variance, sqlglot_exp.VariancePop, sqlglot_exp.Stddev,
            sqlglot_exp.StddevPop, sqlglot_exp.StddevSamp,
        )
        stat_names = {"VAR_POP", "VAR_SAMP", "STDDEV_POP", "STDDEV_SAMP", "VARIANCE", "STDDEV", "STD"}
        try:
            root = sqlglot.parse_one(self.raw_view.raw_select_sql, read="mysql")
        except sqlglot.errors.SqlglotError:
            return ["<unparseable view>"]
        calls = [
            n for n in root.walk()
            if isinstance(n, stat_classes)
            or (isinstance(n, sqlglot_exp.Anonymous) and n.name.upper() in stat_names)
        ]
        if not calls:
            return []
        simple_query = isinstance(root, sqlglot_exp.Select) and not (
            self.raw_view.has_cte
            or self.raw_view.has_subquery_in_from
            or self.raw_view.has_compound_set_op
            or self.raw_view.has_window_func
        )
        compact = lambda text: "".join(ch for ch in text if not ch.isspace()).upper()
        reader_compact = compact(reader_view_ddl)
        top_items = list(root.expressions) if isinstance(root, sqlglot_exp.Select) else []
        issues: List[str] = []
        fixed_aliases: Set[str] = set()
        for node in calls:
            text = node.sql(dialect="mysql")
            if isinstance(node.parent, sqlglot_exp.Window):
                issues.append(text)
                continue
            parsed = _parse_single_agg_expr(text, "__v", dialect=Dialect.MYSQL)
            scale = (
                self._mariadb_statistical_result_scale(parsed)
                if parsed is not None and parsed.agg_func is not None
                else self.MARIADB_UNKNOWN_DEC
            )
            if scale == self.MARIADB_NOT_FIXED_DEC:
                continue
            if scale != self.MARIADB_UNKNOWN_DEC and simple_query:
                position = next(
                    (
                        i for i, item in enumerate(top_items)
                        if item is node or (isinstance(item, sqlglot_exp.Alias) and item.this is node)
                    ),
                    None,
                )
                if position is not None and position < len(self.raw_view.select_items):
                    alias = self.raw_view.select_items[position].alias
                    reader = self._mariadb_statistic_reader_expr(alias, scale)
                    if compact(f"{reader}AS{alias}") in reader_compact:
                        fixed_aliases.add(alias.lower())
                        continue
            issues.append(text)
        # HAVING may also reach an accepted statistic through its select alias
        # (`HAVING CONCAT(v, '') = ...`), which MariaDB evaluates on the
        # fixed-decimal value: refused as well.
        having = root.args.get("having") if isinstance(root, sqlglot_exp.Select) else None
        if having is not None and fixed_aliases:
            for col in having.find_all(sqlglot_exp.Column):
                if not col.table and col.name.lower() in fixed_aliases:
                    issues.append(f"HAVING reference to {col.name}")
        return issues

    def _mysql_untyped_minmax_uses(self) -> List[str]:
        """MIN/MAX uses whose server-chosen result type the planner cannot reproduce.

        Measured natively (each argument type x context, through DML):
        - MySQL 8.4/9.7: MIN/MAX of TINYINT/SMALLINT/MEDIUMINT (any sign),
          YEAR, BIT or BOOL is typed by context, visibly on the wire, when it
          is nested in a projected expression (COALESCE(MAX(ti), 0) is
          BIGINT, MAX(ti) OVER () + 1 is INT) or is a window function over a
          CTE/derived table. INT, INT UNSIGNED and BIGINT are exact there.
        - MariaDB 10.11: grouped and derived-table uses are exact; a window
          MIN/MAX nested in an expression is not for the narrow types above
          and INT UNSIGNED (wrong values for UNSIGNED, YEAR, BIT).
        Those uses are refused. A whole projected MIN/MAX and HAVING (not
        projected) stay supported; an argument of unknown type is refused in
        the refused contexts.
        """
        try:
            root = sqlglot.parse_one(self.raw_view.raw_select_sql, read="mysql")
        except sqlglot.errors.SqlglotError:
            return []
        mariadb = self.subdialect == EngineSubdialect.MARIADB
        derived = self.raw_view.has_cte or self.raw_view.has_subquery_in_from
        top_items = list(root.expressions) if isinstance(root, sqlglot_exp.Select) else []
        having = root.args.get("having") if isinstance(root, sqlglot_exp.Select) else None
        issues: List[str] = []
        for node in root.find_all(sqlglot_exp.Min, sqlglot_exp.Max):
            arg = node.this
            if arg is None:
                continue
            col = self._lookup_source_col_def(arg.sql(dialect="mysql"))
            arg_type = (col.data_type if col is not None else (self._infer_ast_expr_storage_type(arg.sql(dialect="mysql")) or "")).upper()
            arg_tt = parse_type_text(arg_type, Dialect.MYSQL) if arg_type else None
            unsigned = bool(arg_tt is not None and "UNSIGNED" in arg_tt.modifiers)
            base = (
                " ".join(arg_tt.head_words + tuple(m for m in arg_tt.modifiers if m not in ("UNSIGNED", "ZEROFILL")))
                if arg_tt is not None
                else ""
            )
            narrow = base in ("TINYINT", "SMALLINT", "MEDIUMINT", "YEAR", "BOOL", "BOOLEAN") or base.startswith("BIT")
            unknown = not base
            if mariadb:
                affected = narrow or unknown or (base in ("INT", "INTEGER") and unsigned)
            else:
                affected = narrow or unknown
            if not affected:
                continue
            windowed = isinstance(node.parent, sqlglot_exp.Window)
            target = node.parent if windowed and node.parent is not None else node
            if windowed and derived and not mariadb:
                issues.append(target.sql(dialect="mysql"))
                continue
            if mariadb and not windowed:
                continue
            in_having = False
            cur = target.parent
            while cur is not None:
                if cur is having:
                    in_having = True
                    break
                cur = cur.parent
            if in_having:
                continue
            whole_item = any(
                item is target or (isinstance(item, sqlglot_exp.Alias) and item.this is target)
                for item in top_items
            )
            if not whole_item and target.find_ancestor(sqlglot_exp.Select) is root:
                issues.append(target.sql(dialect="mysql"))
        return issues

    def _declared_column_type(self, table: str, column: str) -> Optional[str]:
        """The declared type of ``table.column`` (lower-cased names) of a base table."""
        schema = self._schemas_lower.get(table)
        return next((c.data_type for c in schema.columns.values() if c.name.lower() == column), None) if schema else None

    def _enforce_mariadb_aggregate_left_sides(self) -> None:
        if self.subdialect == EngineSubdialect.MARIADB:
            refuse_mariadb_aggregate_left_sides(
                self.view.raw_select_sql, self._native_aggregate_names(), self._declared_column_type
            )

    def _mariadb_fresh_refresh(self) -> bool:
        """Whether the full refresh must be prepared afresh at every firing (and can be: the
        server's series re-prepares it, `mariadb_fresh_refresh_series`)."""
        return (
            self.subdialect == EngineSubdialect.MARIADB
            and mariadb_fresh_refresh_series(self.engine_version.version)
            and needs_mariadb_fresh_refresh(self.view.raw_select_sql)
        )

    def _enforce_quantified_comparisons(self) -> None:
        refuse_stale_quantified_comparisons(
            self.view.raw_select_sql,
            self.subdialect == EngineSubdialect.MARIADB,
            fresh_refresh=self._mariadb_fresh_refresh(),
        )

    def _enforce_mysql_minmax_typing(self) -> None:
        issues = self._mysql_untyped_minmax_uses()
        if issues:
            from ..engines import UnsupportedMaterializedViewError

            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}' uses {', '.join(dict.fromkeys(issues))} on "
                f"{self.subdialect.value}, whose result type the server derives by context for this "
                "argument type; project MIN/MAX as its own column, or CAST the argument to SIGNED."
            )

    def _enforce_mariadb_statistical_exactness(self, reader_view_ddl: str) -> None:
        if self.subdialect != EngineSubdialect.MARIADB:
            return
        issues = self._mariadb_unreproducible_statistics(reader_view_ddl)
        if issues:
            from ..engines import UnsupportedMaterializedViewError

            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}' uses {', '.join(dict.fromkeys(issues))} on MariaDB, "
                "whose result the materialized view cannot reproduce exactly: MariaDB fixes the "
                "decimals of VAR/STDDEV over exact or FLOAT(M,D) arguments and rounds results to them, "
                "and accumulates window VAR/STDDEV in row order. For a non-window statistic, CAST its "
                "argument to DOUBLE (kept exact by the full refresh), or, under the "
                "FLOAT_REASSOCIATION_ALLOWED opt-in, project the statistic of an exact argument as its "
                "own top-level column of a single-query view. Window VAR/STDDEV are not supported on "
                "MariaDB, whatever the argument type."
            )
