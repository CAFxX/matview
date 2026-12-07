"""MySQL, MariaDB, and NewSQL-specific codegen helpers."""

from __future__ import annotations

import hashlib
import re
from typing import AbstractSet, Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot.optimizer.scope import Scope, traverse_scope

from .._host import MixinHost
from ..aggregate_semantics import is_aggregate_call
from ..engines import (
    AggFunc,
    DEFAULT_OBJECT_PREFIX,
    Dialect,
    EngineSubdialect,
    EngineVersion,
    MaintenanceStrategy,
    UnsupportedMaterializedViewError,
    _SIMPLE_IDENT_RE,
    _SQL_RESERVED_KEYWORDS,
    _sqlglot_dialect,
)
from ..logical_ir import ColumnDef, JoinSpec, SelectItem, TableSchema, ViewSpec
from ..sql_frontend import (
    _has_subquery_ast,
    _split_top_level,
    _unquote_ident,
    _unwrap_outer_parens,
    build_create_view_sql,
    build_insert_select_sql,
    build_select_sql,
    parse_sql_ast,
    quote_sql_identifier,
    tokenize_sql,
)
from .comparison_class import NUMERIC_CLASSES, ClassSet, ComparisonClasses
from .templates import render_procedural_sql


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
    that would hit one are refused; a left side in a HAVING is otherwise maintained.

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
        f"MariaDB {why}: {node.sql(dialect='mysql')!r}. Compute the left side in a derived table and test it "
        "outside: SELECT d.k, d.s IN (SELECT ...) FROM (SELECT k, SUM(c) AS s FROM t GROUP BY k) AS d "
        "(or WHERE d.s IN (SELECT ...) for a HAVING)."
    )


_ORDERING_NODES = (sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE)
# What can make a table a ``const`` table (read once, before the join): a unique-key lookup needs an equality.
_PINNING_NODES = (sqlglot_exp.EQ, sqlglot_exp.NullSafeEQ, sqlglot_exp.In)


def _is_ordering_quantified(node: sqlglot_exp.Expr) -> bool:
    if not isinstance(node, _ORDERING_NODES):
        return False
    right = node.expression
    # sqlglot reads ``ALL ((SELECT ..))`` as a call of a function named ALL.
    return isinstance(right, (sqlglot_exp.Any, sqlglot_exp.All)) or (
        isinstance(right, sqlglot_exp.Anonymous) and str(right.this).upper() in ("ANY", "SOME", "ALL")
    )


def _stands_in_condition(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` is part of a WHERE or JOIN .. ON condition."""
    parent = node.parent
    while parent is not None and not isinstance(parent, (sqlglot_exp.Select, sqlglot_exp.Subquery, sqlglot_exp.SetOperation)):
        if isinstance(parent, (sqlglot_exp.Where, sqlglot_exp.Join)):
            return True
        parent = parent.parent
    return False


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
        equalities = [n for n in root.walk() if isinstance(n, _PINNING_NODES)]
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
            pairs = [(node.this, [node.expression]), (node.expression, [node.this])]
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


def _paren_pairs(toks: Sequence[Any]) -> Dict[int, int]:
    """Token index of each "(" -> index of its ")"."""
    close_of: Dict[int, int] = {}
    stack: List[int] = []
    for i, tok in enumerate(toks):
        if tok.token_type == SQLGlotTokenType.L_PAREN:
            stack.append(i)
        elif tok.token_type == SQLGlotTokenType.R_PAREN and stack:
            close_of[stack.pop()] = i
    return close_of


_GUARD_PREFIX = "IF(RAND() < 0, NULL, "
_ORDERING_TOKENS = {SQLGlotTokenType.LT, SQLGlotTokenType.LTE, SQLGlotTokenType.GT, SQLGlotTokenType.GTE}
# Outside a CASE, an operand of a comparison reaches back no further than one of these.
_OPERAND_BOUNDARIES = _PREDICATE_BOUNDARIES | {SQLGlotTokenType.JOIN, SQLGlotTokenType.USING, SQLGlotTokenType.UNION}


def _is_guard(node: sqlglot_exp.Expr) -> bool:
    return (
        isinstance(node, sqlglot_exp.If)
        and isinstance(node.args.get("this"), sqlglot_exp.LT)
        and isinstance(node.this.this, sqlglot_exp.Rand)
        and isinstance(node.args.get("true"), sqlglot_exp.Null)
    )


def _without_guards(tree: sqlglot_exp.Expr) -> Tuple[sqlglot_exp.Expr, int]:
    """``tree`` with every ``IF(RAND() < 0, NULL, x)`` (below its root) replaced by ``x``, and how many there were."""
    guards = [n for n in tree.walk() if _is_guard(n)]
    for node in reversed(guards):  # innermost first
        node.replace(node.args["false"])
    return tree, len(guards)


def _locate_left_sides(
    sql: str, toks: Sequence[Any], targets: Sequence[sqlglot_exp.Expr]
) -> List[Tuple[int, int, sqlglot_exp.Expr]]:
    """``(start, end, comparison)``: the character span in ``sql`` of the left side of every ordering
    quantified comparison that is (structurally) one of ``targets``, and that target.

    For each ``<|<=|>|>= ANY|SOME|ALL (`` it tries the balanced spans that end just before the operator,
    longest last, and keeps the longest one such that the span plus the rest of the comparison parses to
    a target: the text decides what the left side is, the parser only confirms it."""
    close_of = _paren_pairs(toks)
    spans: List[Tuple[int, int, sqlglot_exp.Expr]] = []
    for i, tok in enumerate(toks):
        if tok.text.upper() not in _QUANTIFIERS or i < 2 or toks[i - 1].token_type not in _ORDERING_TOKENS:
            continue
        if i + 1 not in close_of:
            continue
        op, tail = i - 1, toks[close_of[i + 1]].end + 1
        depth = cases = 0
        best: Optional[Tuple[int, sqlglot_exp.Expr]] = None
        for first in range(op - 1, -1, -1):
            kind = toks[first].token_type
            depth += {SQLGlotTokenType.R_PAREN: 1, SQLGlotTokenType.L_PAREN: -1}.get(kind, 0)
            cases += {SQLGlotTokenType.END: 1, SQLGlotTokenType.CASE: -1}.get(kind, 0)
            if depth < 0 or (depth == 0 and cases == 0 and kind in _OPERAND_BOUNDARIES):
                break
            if depth or cases:
                continue
            try:
                candidate = parse_sql_ast(sql[toks[first].start : tail], dialect=Dialect.MYSQL)
            except sqlglot.errors.SqlglotError:
                continue
            if candidate in targets:
                best = (first, candidate)
        if best is not None:
            spans.append((toks[best[0]].start, toks[op - 1].end + 1, best[1]))
    return spans


def _in_membership_subquery(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` stands inside the subquery of an ``IN`` (or ``= ANY``) predicate."""
    child, parent = node, node.parent
    while parent is not None:
        if isinstance(parent, sqlglot_exp.In) and child is parent.args.get("query"):
            return True
        if isinstance(parent, sqlglot_exp.EQ) and child is parent.expression and isinstance(child, sqlglot_exp.Any):
            return True
        child, parent = parent, parent.parent
    return False


def guard_mysql_quantified_comparisons(sql: str, mariadb: bool = False) -> str:
    """Keep the MySQL or MariaDB answer to ``lhs <|<=|>|>= ANY|SOME|ALL (subquery)`` in a WHERE or JOIN .. ON
    condition fresh when the comparison may be constant for the rows the query scans.

    MySQL 8.4 rewrites such a comparison into a ``MAX``/``MIN`` comparison. When its left side is a
    column of a ``const`` table (a one-row derived table or CTE, a table read by a unique key) it folds
    the whole condition to a constant once, keeping one fact -- whether the subquery produced a row --
    across the executions of a cached trigger statement: after the subquery's table is emptied the
    predicate keeps answering for the rows it had, and the stored view goes stale. Measured on 8.4
    over all operators and their negations, with random fillings and emptyings of the subquery's table:
    stale for these left sides (and for const tables this analysis cannot see, see TODO.md), and never
    for a literal, an uncorrelated scalar subquery, a column of a scanned table, nor in a HAVING,
    select list, GROUP BY or ORDER BY.

    MariaDB 11.8 goes stale the same way only inside an ``IN`` subquery (``< ALL`` and the like over a
    table read by its primary key), and the wrapper makes it stale elsewhere (two nested ``ALL`` over a
    derived constant): ``mariadb`` guards the comparisons inside ``IN`` subqueries only.

    The guard makes such a left side non-constant: ``lhs`` becomes ``IF(RAND() < 0, NULL, lhs)`` (the
    condition is never true, so value and type stay; checked over every pair of column types). The
    subquery is untouched, so the server accepts and rejects the same bodies as for the live view, and
    keeps evaluating it once against its cached MIN/MAX, so the cost stays linear. Where the text cannot
    decide whether the table behind a column is const (a derived table may hold one row, a table behind
    an equality may be read by a unique key) the guard applies, costing a function call per row; a left
    side with a column that surely varies, or with none, is left to the engine.

    Only the left side changes: the wrapper is inserted at its character offsets, everything else is
    returned byte for byte (regenerating the SQL would change what it means: a double-quoted string
    becomes an identifier, ``CAST(x AS REAL)`` a ``FLOAT``). Two comparisons with the same text and
    structure are guarded alike. The result is checked by parsing it: without the wrappers it must be
    the tree it started from, else the view is refused. The text is returned unchanged when nothing is
    guarded."""
    root = parse_sql_ast(sql, dialect=Dialect.MYSQL)
    try:
        sources: Optional[_Sources] = _Sources(root)
    except sqlglot.errors.SqlglotError:  # a query sqlglot cannot scope: guard every condition
        sources = None
    toks = sqlglot.tokenize(sql, read="mysql")
    bare_null_safe = any(a.text == "<=>" and b.text != "(" for a, b in zip(toks, toks[1:]))
    targets: List[sqlglot_exp.Expr] = []
    for node in root.walk():
        # A row left side is not rewritten by the server into a MIN/MAX comparison.
        if not (_is_ordering_quantified(node) and _stands_in_condition(node)) or isinstance(node.this, sqlglot_exp.Tuple):
            continue
        parent, operand = node.parent, node
        # sqlglot puts parentheses of its own after ``<=>``.
        if isinstance(parent, sqlglot_exp.Paren) and isinstance(parent.parent, sqlglot_exp.NullSafeEQ) and bare_null_safe:
            parent, operand = parent.parent, parent
        if isinstance(parent, (sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.NullSafeEQ)) and operand is parent.expression:
            # The server groups these from the left, the parser does not: the left side to guard is another one.
            raise UnsupportedMaterializedViewError(
                f"the server compares {parent.this.sql(dialect='mysql')!r} before the quantified comparison in "
                f"{parent.sql(dialect='mysql')!r}. Parenthesize the comparison you mean."
            )
        if mariadb and not _in_membership_subquery(node):
            continue
        varies, bound = sources.classify(node.this) if sources is not None else (False, True)
        if bound and not varies:
            targets.append(node)
    if not targets:
        return sql
    located = _locate_left_sides(sql, toks, targets)
    refusal = UnsupportedMaterializedViewError(
        "MySQL 8.4 may keep the answer of a quantified comparison across trigger executions when its left "
        "side is a constant table, and this view's comparison could not be located in the text to guard "
        "it. Compute the left side in a derived table and compare its column: "
        "FROM (SELECT <expr> AS k FROM ...) AS d WHERE d.k > ALL (SELECT ...)."
    )
    if any(all(node != found for _, _, found in located) for node in targets):
        raise refusal
    # Nested left sides: a prefix at every start and a ")" at every end, in text order.
    inserts = sorted([(start, True) for start, _, _ in located] + [(end, False) for _, end, _ in located])
    pieces: List[str] = []
    cursor = 0
    for position, opens in inserts:
        pieces += [sql[cursor:position], _GUARD_PREFIX if opens else ")"]
        cursor = position
    result = "".join(pieces) + sql[cursor:]
    try:
        before, existing = _without_guards(root)
        after, found = _without_guards(parse_sql_ast(result, dialect=Dialect.MYSQL))
    except sqlglot.errors.SqlglotError:
        raise refusal from None
    if found != existing + len(located) or before != after:
        raise refusal
    return result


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
                "(SELECT (SELECT ...) AS m) AS d, then d.m IN (SELECT ...). A correlated subquery must "
                "qualify the outer column it reads."
            )
    loose = [n for n in found_predicates if _loose_left_side(n, _LOOSE_OPERATORS)]
    if not wanted and not loose:
        return sql
    toks = sqlglot.tokenize(sql, read="mysql")
    close_of = _paren_pairs(toks)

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

        if re.search(r"\b(?:DECIMAL|NUMERIC|DEC|FIXED)\b", source_type):
            precision_scale = self._numeric_precision_scale_from_type(source_type)
            scale = precision_scale[1] if precision_scale else 0
            return min(30, scale + self.engine_version.mariadb_div_precision_increment)

        if re.search(r"\b(?:TINYINT|SMALLINT|MEDIUMINT|INTEGER|INT|BIGINT|SERIAL)\b", source_type):
            return min(30, self.engine_version.mariadb_div_precision_increment)

        float_match = re.search(
            r"\b(?:FLOAT|DOUBLE|REAL)\s*\(\s*\d+\s*,\s*(\d+)\s*\)",
            source_type,
        )
        if float_match:
            return min(int(float_match.group(1)) + 4, self.MARIADB_NOT_FIXED_DEC)
        if any(token in source_type for token in ("FLOAT", "DOUBLE", "REAL")):
            return self.MARIADB_NOT_FIXED_DEC

        exact_type = self._exact_numeric_precision_scale(item.arg_expr or "")
        if exact_type is not None:
            return min(30, exact_type[1] + self.engine_version.mariadb_div_precision_increment)
        inferred = self._infer_ast_expr_storage_type(item.arg_expr) if item.arg_expr else None
        if inferred is not None and re.fullmatch(r"(?:DOUBLE(?: PRECISION)?|FLOAT|REAL)", inferred.strip().upper()):
            return self.MARIADB_NOT_FIXED_DEC
        return self.MARIADB_UNKNOWN_DEC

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
          column is ROUND(col, <native decimals>). Any other occurrence is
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
        compact = lambda text: re.sub(r"\s+", "", text).upper()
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
                    if compact(f"ROUND({alias},{scale})AS{alias}") in reader_compact:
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
            unsigned = "UNSIGNED" in arg_type
            base = re.sub(r"\s*\(\d+\)", "", arg_type).replace(" UNSIGNED", "").replace(" ZEROFILL", "").strip()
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
