"""Exact routing for aggregates the algebraic compiler does not decompose.

Aggregates outside ``AggFunc`` (``JSON_AGG``, ``percentile_cont``,
``mode()``, ``ANY_VALUE``, ``regr_*``, user-defined aggregates, ...) and
``GROUP BY ROLLUP/CUBE/GROUPING SETS`` are maintained by re-running the view's
original query:

* group-scoped recompute (``GROUP_SCOPED_DELTA``) when the view has a plain
  ``GROUP BY`` and every aggregate's result is a function of its group's
  multiset of rows (or is fed its rows in a total order);
* full refresh (``ATOMIC_QUERY_SYNC``) otherwise: order-sensitive aggregates
  without a total aggregate-level ``ORDER BY`` (a group-scoped recompute reads
  the rows through a different plan than the live view), grouping sets, and
  non-aggregate expressions that cannot be classified (user-defined aggregates
  in a grouped view).

Each fallback is announced through ``matview.diagnostics``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from ._host import MixinHost
from .aggregate_semantics import (
    _is_distinct_call,
    aggregate_calls,
    known_aggregate_names,
    aggregate_order_keys,
    is_order_sensitive,
    call_name,
    has_grouping_sets,
    iter_unordered_order_sensitive_calls,
)
from .diagnostics import Diagnostic, DiagnosticSeverity, Strategy, exact_fallback_message, relaxed_message
from .engines import AggFunc, Dialect, MaintenanceStrategy, UnsupportedMaterializedViewError, _sqlglot_dialect
from .from_shapes import group_members, has_parenthesized_join, is_function_item, pragma_items, reads_from_function
from .logical_ir import SelectItem
from .native_functions import unclassified_calls
from .sql_frontend import _unwrap_pg_catalog_agg_node, parse_sql_ast, rendered_call_head
from .sql_type_text import parse_type_text, strip_type_collation

# Diagnostic codes (matview.diagnostics registry is open).
UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE = "UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE"
DISTINCT_AGGREGATE_GROUP_RECOMPUTE = "DISTINCT_AGGREGATE_GROUP_RECOMPUTE"
UNRECOGNIZED_AGGREGATE_FULL_REFRESH = "UNRECOGNIZED_AGGREGATE_FULL_REFRESH"
ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH = "ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH"
OPAQUE_AGGREGATE_FULL_REFRESH = "OPAQUE_AGGREGATE_FULL_REFRESH"
GROUPING_SETS_FULL_REFRESH = "GROUPING_SETS_FULL_REFRESH"
UNCLASSIFIED_FUNCTION_FULL_REFRESH = "UNCLASSIFIED_FUNCTION_FULL_REFRESH"


# MySQL/MariaDB result-metadata types that matview.native_functions decodes with
# their family and modifiers intact (sign, DECIMAL precision/scale, fractional
# seconds). Character and binary types are not: the protocol length is in bytes
# and the collation is not carried, so the static inference keeps those.
_MYSQL_COMPLETE_METADATA_TYPES = frozenset(
    {
        sqlglot_exp.DataType.Type.TINYINT, sqlglot_exp.DataType.Type.UTINYINT,
        sqlglot_exp.DataType.Type.SMALLINT, sqlglot_exp.DataType.Type.USMALLINT,
        sqlglot_exp.DataType.Type.MEDIUMINT, sqlglot_exp.DataType.Type.UMEDIUMINT,
        sqlglot_exp.DataType.Type.INT, sqlglot_exp.DataType.Type.UINT,
        sqlglot_exp.DataType.Type.BIGINT, sqlglot_exp.DataType.Type.UBIGINT,
        sqlglot_exp.DataType.Type.FLOAT, sqlglot_exp.DataType.Type.DOUBLE,
        sqlglot_exp.DataType.Type.DECIMAL, sqlglot_exp.DataType.Type.DATE,
        sqlglot_exp.DataType.Type.TIME, sqlglot_exp.DataType.Type.DATETIME,
        sqlglot_exp.DataType.Type.TIMESTAMP, sqlglot_exp.DataType.Type.TIMESTAMPTZ,
        sqlglot_exp.DataType.Type.YEAR, sqlglot_exp.DataType.Type.JSON,
    }
)


def _mysql_metadata_type_is_complete(native_t: str) -> bool:
    """True when a server-reported MySQL/MariaDB type (see
    ``_MYSQL_COMPLETE_METADATA_TYPES``) describes the column completely."""
    try:
        parsed = sqlglot_exp.DataType.build(native_t, dialect=_sqlglot_dialect(Dialect.MYSQL))
    except sqlglot.errors.SqlglotError:
        return False
    return parsed.this in _MYSQL_COMPLETE_METADATA_TYPES


@dataclass(frozen=True)

class ExactRoutingFallback:
    """One routing fallback, worded through matview.diagnostics."""

    code: str
    strategy: Strategy
    reason: str
    cost: str
    remedy: str
    expressions: Tuple[str, ...]
    relaxed_text: str = ""

    def message(self) -> str:
        if self.relaxed_text:
            return self.relaxed_text
        return exact_fallback_message(self.strategy, self.reason, self.cost, self.remedy)


GROUP_RECOMPUTE_COST = (
    "every write recomputes each affected group from the base rows with the view's own "
    "aggregate: O(rows in the group) with an index on the GROUP BY columns "
    "(recommended_base_indexes), O(table) without, on every engine."
)
FULL_REFRESH_COST = (
    "every write re-runs the whole view query: O(table) once per statement on PostgreSQL, "
    "once per changed row on SQLite, MySQL and MariaDB; all writers of the view's tables "
    "serialize on the refresh, and concurrent MySQL/MariaDB writers can deadlock "
    "(error 1213: retry the transaction)."
)

# Per-code opt-in that accepts a non-reproducible element order of string /
# array / JSON aggregates (separate from the floating-point policy's
# FLOAT_REASSOCIATION_ALLOWED).
AGGREGATE_ORDER_OPT_IN = "AGGREGATE_ORDER_NOT_REPRODUCIBLE"
ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE = "ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE"

# sqlglot models these window functions as AggFunc subclasses; they are not
# aggregates over the partition's multiset (their maintenance is the window
# partition path's).
_WINDOW_ONLY_FUNCS: Tuple[type, ...] = (
    sqlglot_exp.Rank, sqlglot_exp.DenseRank, sqlglot_exp.PercentRank, sqlglot_exp.CumeDist,
    sqlglot_exp.Ntile, sqlglot_exp.Lag, sqlglot_exp.Lead, sqlglot_exp.FirstValue,
    sqlglot_exp.LastValue, sqlglot_exp.NthValue,
)
# Window functions whose output depends on the relative order among equal-ORDER BY
# peers within a partition (unlike RANK / DENSE_RANK / PERCENT_RANK / CUME_DIST,
# which assign identical values to all peers).
_TIE_DEPENDENT_WINDOW_FUNCS: Tuple[type, ...] = (
    sqlglot_exp.RowNumber,
    sqlglot_exp.Ntile,
    sqlglot_exp.Lag,
    sqlglot_exp.Lead,
    sqlglot_exp.FirstValue,
    sqlglot_exp.LastValue,
    sqlglot_exp.NthValue,
)
_TIE_DEPENDENT_WINDOW_NAMES = frozenset(
    {
        "ROW_NUMBER",
        "NTILE",
        "LAG",
        "LEAD",
        "FIRST_VALUE",
        "LAST_VALUE",
        "NTH_VALUE",
        "NTH_VALUE_FROM_FIRST",
        "NTH_VALUE_FROM_LAST",
    }
)

# Aggregates with an algebraic delta rule (the decomposition targets).
_ALGEBRAIC_AGGREGATE_NAMES = frozenset(
    {
        "COUNT", "SUM", "TOTAL", "AVG", "MIN", "MAX",
        "VAR_POP", "VARIANCE", "VARIANCE_POP", "VAR_SAMP", "VARIANCE_SAMP",
        "STDDEV_POP", "STDDEV", "STD", "STDDEV_SAMP",
        "BIT_AND", "BIT_OR", "BIT_XOR",
        "BOOL_AND", "EVERY", "BOOL_OR",
    }
)
# DISTINCT aggregates supported algebraically on a single table without FILTER.
_ALGEBRAIC_SINGLE_TABLE_DISTINCT_NAMES = frozenset({"COUNT", "SUM", "TOTAL", "AVG"})
# Recognized (AggFunc) aggregates without an algebraic rule, as sqlglot
# renders them per dialect; their storage types are inferred by the dialect.
_RECOGNIZED_HOLISTIC_NAMES = frozenset({"GROUP_CONCAT", "STRING_AGG", "JSON_GROUP_ARRAY", "JSON_GROUP_OBJECT", "ARRAY_AGG"})
_PG_FLOAT8_AGGREGATES = frozenset(
    {
        "CORR", "COVAR_POP", "COVAR_SAMP", "REGR_AVGX", "REGR_AVGY", "REGR_INTERCEPT",
        "REGR_R2", "REGR_SLOPE", "REGR_SXX", "REGR_SXY", "REGR_SYY",
        "PERCENT_RANK", "CUME_DIST",
    }
)
_PG_RANGE_TO_MULTIRANGE = {
    "INT4RANGE": "INT4MULTIRANGE",
    "INT8RANGE": "INT8MULTIRANGE",
    "NUMRANGE": "NUMMULTIRANGE",
    "TSRANGE": "TSMULTIRANGE",
    "TSTZRANGE": "TSTZMULTIRANGE",
    "DATERANGE": "DATEMULTIRANGE",
}


class ExactAggregateRoutingMixin(MixinHost):
    """Planner hooks that route unrecognized aggregates to exact strategies."""

    # ------------------------------------------------------------------ AST
    def _exact_routing_select_ast(self) -> Optional[sqlglot_exp.Expr]:
        try:
            return parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except (sqlglot.errors.SqlglotError, ValueError):
            return None

    def _item_ast(self, raw_expr: str) -> Optional[sqlglot_exp.Expr]:
        try:
            return parse_sql_ast(raw_expr, dialect=self.dialect)
        except (sqlglot.errors.SqlglotError, ValueError):
            return None

    # ------------------------------------------------------- classification
    def _native_aggregate_names(self) -> frozenset[str]:
        """User-defined aggregates classified through the engine catalog."""
        return frozenset(n for n, _ in self.view.native_aggregates)

    def _view_has_grouping_sets(self) -> bool:
        q = self._exact_routing_select_ast()
        if q is None:
            return False
        selects = [q] if isinstance(q, sqlglot_exp.Select) else list(q.find_all(sqlglot_exp.Select))
        return any(has_grouping_sets(s) for s in selects)

    def _order_keys_cover_every_primary_key(
        self, keys: Sequence[sqlglot_exp.Expr], call: Optional[sqlglot_exp.Expr] = None
    ) -> bool:
        """Whether ORDER BY keys are a total order over the view's input rows.

        A source table is *determined* when its whole primary key is among the
        keys (qualified by its alias when the view joins several tables), or
        when an inner-join ON clause equates every one of its primary-key
        columns with a column of an already determined table (it then joins at
        most one row per determined row: ``t JOIN d ON t.g = d.g`` with
        ``d.g`` the key of ``d``). The order is total when every source is
        determined: the keys then identify each input row.

        ``X LEFT JOIN Y ON ...`` contributes its equalities too: binding Y's
        (the NULL-extended side's) key to X's columns is always sound, and
        binding X's key to Y's columns is sound when the aggregated arguments
        of ``call`` read only Y: X rows without a match tie on Y's NULL keys
        but contribute identical all-NULL elements."""
        v = self.view
        if v.has_cte or v.has_subquery_in_from or v.has_compound_set_op or not v.joins:
            return False
        key_cols = [k for k in keys if isinstance(k, sqlglot_exp.Column)]
        single = len(v.joins) == 1
        sources: List[Tuple[str, Set[str], Tuple[str, ...]]] = []
        for j in v.joins:
            ts = self._schemas_lower.get(j.table_name.lower())
            if ts is None:
                return False
            pk_cols = tuple(c.lower() for c in ts.effective_pk_columns())
            if not pk_cols:
                return False
            if self.dialect == Dialect.SQLITE:
                # A non-STRICT SQLite PRIMARY KEY admits NULLs (rows tie on
                # them) unless declared NOT NULL or an INTEGER PRIMARY KEY
                # (the rowid alias).
                defs = {k.lower(): cd for k, cd in ts.columns.items()}
                for c in pk_cols:
                    cd = defs.get(c)
                    if cd is None or not (cd.not_null or cd.is_rowid_alias):
                        return False
            # Only the name visible in the query identifies the occurrence
            # (FROM t JOIN t AS b: t.id orders t's rows, not b's).
            visible = (j.alias or j.table_name).lower()
            sources.append((visible, {visible}, pk_cols))

        def _owner(col: sqlglot_exp.Column) -> Optional[str]:
            if col.table:
                for alias, names, _pk in sources:
                    if col.table.lower() in names:
                        return alias
                return None
            return sources[0][0] if single else None

        determined: Set[str] = set()
        for alias, _names, pk in sources:
            if all(any(kc.name.lower() == c and _owner(kc) == alias for kc in key_cols) for c in pk):
                determined.add(alias)
        # Aggregated argument columns (outside the call's ORDER BY).
        arg_owners: Optional[Set[Optional[str]]] = None
        if call is not None:
            key_col_ids = {id(c) for o in call.find_all(sqlglot_exp.Ordered) for c in o.find_all(sqlglot_exp.Column)}
            arg_owners = {_owner(c) for c in call.find_all(sqlglot_exp.Column) if id(c) not in key_col_ids}
        # Equalities from join ON clauses: (a, b, NULL-extended alias or None).
        equalities: List[Tuple[sqlglot_exp.Column, sqlglot_exp.Column, Optional[str]]] = []
        for j in v.joins:
            jt = j.join_type.upper()
            if not j.on_condition:
                continue
            if jt in ("FROM", "INNER JOIN", "JOIN"):
                nullable: Optional[str] = None
            elif jt.startswith("LEFT"):
                nullable = (j.alias or j.table_name).lower()
            else:
                continue  # RIGHT/FULL joins: not used
            on_ast = self._item_ast(j.on_condition)
            if on_ast is None:
                continue
            conjuncts: List[sqlglot_exp.Expr] = []
            stack: List[sqlglot_exp.Expr] = [on_ast]
            while stack:
                node = stack.pop()
                while isinstance(node, sqlglot_exp.Paren):
                    node = node.this
                if isinstance(node, sqlglot_exp.And):
                    stack.extend([node.this, node.expression])
                else:
                    conjuncts.append(node)
            for eq in conjuncts:  # only equalities every joined row satisfies (no OR branches)
                if (
                    isinstance(eq, sqlglot_exp.EQ)
                    and isinstance(eq.this, sqlglot_exp.Column)
                    and isinstance(eq.expression, sqlglot_exp.Column)
                ):
                    equalities.append((eq.this, eq.expression, nullable))
        changed = True
        while changed:
            changed = False
            for alias, _names, pk in sources:
                if alias in determined:
                    continue
                bound: Set[str] = set()
                for a, b, nullable in equalities:
                    for mine, other in ((a, b), (b, a)):
                        if _owner(mine) != alias or _owner(other) not in determined:
                            continue
                        if nullable is not None and alias != nullable and (
                            arg_owners is None or arg_owners != {nullable}
                        ):
                            continue  # preserved side from the NULL-extended side: see docstring
                        if not self._equality_binds_key(mine, other):
                            continue
                        bound.add(mine.name.lower())
                if all(c in bound for c in pk):
                    determined.add(alias)
                    changed = True
        return all(alias in determined for alias, _n, _p in sources)

    def _equality_binds_key(self, mine: sqlglot_exp.Column, other: sqlglot_exp.Column) -> bool:
        """Whether ``mine = other`` matches at most one row per value of
        ``other`` when ``mine`` is (part of) a unique key: the comparison must
        be no coarser than the key's uniqueness. Collations decide that for
        text, and the declared collation/charset is not known here (SQLite
        uses the left operand's collation, e.g. NOCASE; MySQL/MariaDB default
        collations are case-insensitive; a PostgreSQL COLLATE may be
        nondeterministic), so only these equalities bind:

        * integer = integer (no collation; MySQL compares VARCHAR with INT as
          floating point, '1' and '01' both equal 1);
        * SQLite: the bound key is the INTEGER PRIMARY KEY rowid alias, which
          holds only integers (any value of ``other`` converts to at most one);
        * PostgreSQL text/varchar = text/varchar without an explicit COLLATE
          (the database default collation is deterministic: equality is byte
          equality); citext and bpchar are excluded."""
        d_mine = self._lookup_col_def(mine.sql(dialect=_sqlglot_dialect(self.dialect)))
        d_other = self._lookup_col_def(other.sql(dialect=_sqlglot_dialect(self.dialect)))
        if d_mine is None or d_other is None:
            return False

        if self.dialect == Dialect.SQLITE:
            return d_mine.is_rowid_alias
        if _is_integer_type_text(d_mine.data_type, self.dialect) and _is_integer_type_text(d_other.data_type, self.dialect):
            return True
        if self.dialect == Dialect.POSTGRES:
            return all(_is_pg_plain_text_type(d.data_type) for d in (d_mine, d_other))
        return False

    def _unordered_order_sensitive_aggregates(self, *, include_relaxed: bool = False) -> List[str]:
        """SQL of order-sensitive aggregate calls whose result a group-scoped
        recompute cannot reproduce exactly:

        * aggregates the planner recognizes (GROUP_CONCAT, STRING_AGG,
          ARRAY_AGG, json_group_*) WITHOUT an aggregate-level ORDER BY: their
          element order is whatever the engine's plan reads, and a recompute
          restricted to one group reads through another plan (observed on
          MariaDB 11.8). With an ORDER BY they keep their strategy.
          ``accept_limitations=['AGGREGATE_ORDER_NOT_REPRODUCIBLE']``
          relaxes this (``include_relaxed`` lists them anyway);
        * other order-sensitive aggregates without a total aggregate-level
          ORDER BY (one covering every source primary key)."""
        relaxed = AGGREGATE_ORDER_OPT_IN in set(self.accepted_limitations)
        out: List[str] = []
        exprs = [it.raw_expr for it in self.view.select_items]
        if self.view.having_clause:
            exprs.append(self.view.having_clause)
        sg_d = _sqlglot_dialect(self.dialect)
        for raw in exprs:
            node = self._item_ast(raw)
            if node is None:
                continue
            for call in iter_unordered_order_sensitive_calls(
                node, self._order_keys_cover_every_primary_key, self._native_aggregate_names(), sg_d
            ):
                if self._is_float_policy_aggregate(call):
                    continue
                name = call_name(call, sg_d)
                if name in _ALGEBRAIC_AGGREGATE_NAMES:
                    continue
                if relaxed and not include_relaxed:
                    continue  # per-code opt-in: the group recompute
                out.append(call.sql(dialect=sg_d))
        out.extend(self._unordered_window_aggregates(include_relaxed=include_relaxed))
        return out

    def _unordered_window_aggregates(self, *, include_relaxed: bool = False) -> List[str]:
        """Window functions whose output depends on the scan/sort order among
        equal-``ORDER BY`` peers within a partition when the window's partition
        and ordering keys do not form a total order over every source's primary
        key:

        * order-sensitive window aggregates (``STRING_AGG``, ``ARRAY_AGG``,
          ``JSON_AGG``, ``GROUP_CONCAT``, ...);
        * tie-dependent ranking/navigation window functions (``ROW_NUMBER``,
          ``NTILE``, ``LAG``, ``LEAD``, ``FIRST_VALUE``, ``LAST_VALUE``,
          ``NTH_VALUE``);
        * any window function with a non-whole-partition ``ROWS`` frame
          (which cuts inside peer groups in scan/sort order).

        A partition-scoped recompute sorts only the affected partition(s) (or
        scans through a partition index), so unstable sorts / different scan
        orders permute tied rows differently from the live query."""
        if not self.view.has_window_func or self._extract_window_partition_keys() is None:
            return []
        relaxed = AGGREGATE_ORDER_OPT_IN in set(self.accepted_limitations)
        if relaxed and not include_relaxed:
            return []
        sg_d = _sqlglot_dialect(self.dialect)
        out: List[str] = []
        for it in self.view.select_items:
            node = self._item_ast(it.raw_expr)
            if node is None:
                continue
            for win in node.find_all(sqlglot_exp.Window):
                func: Optional[sqlglot_exp.Expr] = win.this if isinstance(win.this, sqlglot_exp.Expr) else None
                while func is not None:
                    if isinstance(
                        func,
                        (sqlglot_exp.Filter, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls),
                    ) and isinstance(func.this, sqlglot_exp.Expr):
                        func = func.this
                        continue
                    unwrapped_pg = _unwrap_pg_catalog_agg_node(func, self.dialect)
                    if unwrapped_pg is not None and unwrapped_pg is not func:
                        func = unwrapped_pg
                        continue
                    break
                is_tie_dep_win_fn = isinstance(func, _TIE_DEPENDENT_WINDOW_FUNCS) or (
                    isinstance(func, sqlglot_exp.Anonymous)
                    and str(func.name).upper() in _TIE_DEPENDENT_WINDOW_NAMES
                )
                spec = win.args.get("spec")
                has_rows_frame = False
                if (
                    isinstance(spec, sqlglot_exp.WindowSpec)
                    and str(spec.args.get("kind") or "").upper() == "ROWS"
                ):
                    is_whole_part = (
                        str(spec.args.get("start") or "").upper() == "UNBOUNDED"
                        and str(spec.args.get("start_side") or "").upper() == "PRECEDING"
                        and str(spec.args.get("end") or "").upper() == "UNBOUNDED"
                        and str(spec.args.get("end_side") or "").upper() == "FOLLOWING"
                    )
                    has_rows_frame = not is_whole_part
                is_order_sensitive_win_agg = (
                    isinstance(func, (sqlglot_exp.AggFunc, sqlglot_exp.Anonymous))
                    and not isinstance(func, _WINDOW_ONLY_FUNCS)
                    and (
                        not isinstance(func, sqlglot_exp.Anonymous)
                        or str(func.name).upper()
                        in (known_aggregate_names(sg_d) | self._native_aggregate_names())
                    )
                    and is_order_sensitive(func)
                    and not self._is_float_policy_aggregate(func)
                    and call_name(func, sg_d) not in _ALGEBRAIC_AGGREGATE_NAMES
                )
                if not (is_tie_dep_win_fn or has_rows_frame or is_order_sensitive_win_agg):
                    continue
                part_keys = [
                    p for p in (win.args.get("partition_by") or ()) if isinstance(p, sqlglot_exp.Expr)
                ]
                order = win.args.get("order")
                order_keys = (
                    [o.this if isinstance(o, sqlglot_exp.Ordered) else o for o in order.expressions]
                    if isinstance(order, sqlglot_exp.Order)
                    else []
                )
                if not order_keys and is_order_sensitive_win_agg and isinstance(func, sqlglot_exp.Expr):
                    order_keys = aggregate_order_keys(func, sg_d) or []
                total_keys = [*part_keys, *order_keys]
                if (
                    total_keys
                    and not (
                        is_order_sensitive_win_agg
                        and isinstance(func, sqlglot_exp.Expr)
                        and _is_distinct_call(func)
                    )
                    and self._order_keys_cover_every_primary_key(
                        total_keys, func if isinstance(func, sqlglot_exp.Expr) else None
                    )
                ):
                    continue
                out.append(win.sql(dialect=sg_d))
        return out

    @staticmethod
    def _is_float_policy_aggregate(call: sqlglot_exp.Expr) -> bool:
        """SUM/AVG/VAR/STDDEV are governed by the floating-point policy
        (FLOAT_REASSOCIATION_ALLOWED), not by this routing."""
        return isinstance(
            call,
            (
                sqlglot_exp.Sum, sqlglot_exp.Avg, sqlglot_exp.Stddev, sqlglot_exp.StddevPop,
                sqlglot_exp.StddevSamp, sqlglot_exp.Variance, sqlglot_exp.VariancePop,
            ),
        )

    def _opaque_grouped_items(self) -> List[SelectItem]:
        """Non-aggregate items of a grouped view that call a function sqlglot
        does not know over columns that are not GROUP BY keys: in valid SQL
        such a call is an aggregate (typically user-defined)."""
        v = self.view
        if not v.group_by_cols:
            return []
        group_exprs = {g.strip().lower() for g in v.group_by_cols}
        group_names = set()
        for g in v.group_by_cols:
            g_ast = self._item_ast(g)
            if isinstance(g_ast, sqlglot_exp.Column):
                group_names.add(g_ast.name.lower())
        # GROUP BY 1 groups by the select item itself. (A GROUP BY name is
        # not resolved to an output alias here: PostgreSQL prefers an input
        # column of that name, so the item may still aggregate.)
        grouped_items = {
            int(g) - 1 for g in group_exprs if g.isdigit() and 1 <= int(g) <= len(v.select_items)
        }
        out: List[SelectItem] = []
        for idx, it in enumerate(v.select_items):
            if it.is_aggregate or it.raw_expr.strip().lower() in group_exprs or idx in grouped_items:
                continue
            node = self._item_ast(it.raw_expr)
            if node is None or node.find(sqlglot_exp.Window):
                continue
            calls = [a for a in node.find_all(sqlglot_exp.Anonymous)]
            if not calls:
                continue
            for call in calls:
                cols = [c for c in call.find_all(sqlglot_exp.Column)]
                if any(c.name.lower() not in group_names and c.sql().lower() not in group_exprs for c in cols):
                    out.append(it)
                    break
        return out

    def _has_unrecognized_aggregate(self, item: SelectItem) -> bool:
        if not item.is_aggregate or item.agg_func is not None:
            return False
        node = self._item_ast(item.raw_expr)
        if node is None:
            return False
        sg_d = _sqlglot_dialect(self.dialect)
        return any(
            isinstance(call, sqlglot_exp.WithinGroup)
            or call_name(call, sg_d) not in _ALGEBRAIC_AGGREGATE_NAMES | _RECOGNIZED_HOLISTIC_NAMES
            for call in aggregate_calls(node, self._native_aggregate_names(), sg_d)
        )

    # -------------------------------------------------------------- routing
    def _exact_full_refresh_fallback(self) -> Optional[ExactRoutingFallback]:
        """The full-refresh fallback this view needs for an exact result, if any."""
        if self._view_has_grouping_sets():
            return ExactRoutingFallback(
                GROUPING_SETS_FULL_REFRESH,
                Strategy.FULL_REFRESH,
                "GROUP BY ROLLUP/CUBE/GROUPING SETS (or WITH ROLLUP) is not decomposed into "
                "incrementally maintained grouping levels yet.",
                FULL_REFRESH_COST,
                "rewrite the view as a UNION ALL of plain GROUP BY queries, one per grouping level, "
                "so that each level is maintained incrementally.",
                (),
            )
        unclassified = self._unclassified_functions()
        if unclassified:
            names = sorted({n for n, _ in unclassified})
            whys = sorted({w for _, w in unclassified})
            return ExactRoutingFallback(
                UNCLASSIFIED_FUNCTION_FULL_REFRESH,
                Strategy.FULL_REFRESH,
                f"function(s) {', '.join(names)} could not be classified as aggregate or scalar "
                f"({'; '.join(whys)}); an aggregate and a scalar call give different results, and only "
                f"re-running the original query is exact for both.",
                FULL_REFRESH_COST,
                "let the connection read the function catalog (MySQL: SELECT on "
                "performance_schema.user_defined_functions; MariaDB: SELECT on mysql.func and "
                "mysql.proc; SQLite: a driver/build with PRAGMA function_list), or register the view "
                "through MaterializedViewManager on a connection instead of generating it offline.",
                tuple(names),
            )
        if self.view.has_cte or self.view.has_compound_set_op:
            return None  # these shapes are full-refresh already
        unordered = self._unordered_order_sensitive_aggregates()
        if unordered:
            if self.view.has_window_func and not self.view.group_by_cols:
                why = (
                    "the result of " + ", ".join(unordered) + " depends on the scan/sort order "
                    "among tied rows in a partition, and only a full evaluation of the original "
                    "query reads them as the live view does."
                )
                remedy = (
                    "add an ORDER BY inside the window (or aggregate call) that is a total order "
                    "of the input rows (it covers the primary key of every source, e.g. "
                    "OVER (PARTITION BY g ORDER BY v, <pk>)) to enable the partition-scoped "
                    "recompute, or accept non-reproducible tie-breaking/order with "
                    "accept_limitations=['AGGREGATE_ORDER_NOT_REPRODUCIBLE'] (relaxed)."
                )
            else:
                why = (
                    "the result of " + ", ".join(unordered) + " depends on the order in which the "
                    "group's rows are read, and only a full evaluation of the original query reads "
                    "them as the live view does."
                )
                remedy = (
                    "add an ORDER BY inside the aggregate call (or the window) that is a total order of "
                    "the input rows (it covers the primary key of every source, e.g. "
                    "ARRAY_AGG(x ORDER BY <pk>)) to enable the group-scoped recompute, or accept a "
                    "non-reproducible element order with accept_limitations="
                    "['AGGREGATE_ORDER_NOT_REPRODUCIBLE'] (relaxed)."
                )
            return ExactRoutingFallback(
                ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH,
                Strategy.FULL_REFRESH,
                why,
                FULL_REFRESH_COST,
                remedy,
                tuple(unordered),
            )
        if self.view.has_window_func:
            return None  # partition-scoped window maintenance handles the rest
        opaque = self._opaque_grouped_items()
        if opaque:
            return ExactRoutingFallback(
                OPAQUE_AGGREGATE_FULL_REFRESH,
                Strategy.FULL_REFRESH,
                "the expression(s) " + ", ".join(it.raw_expr for it in opaque) + " call a function "
                "that is not a known built-in over non-GROUP BY columns (a user-defined aggregate), "
                "whose order sensitivity is unknown.",
                FULL_REFRESH_COST,
                "no change is needed for an exact result.",
                tuple(it.raw_expr for it in opaque),
            )
        return None

    def _unclassified_functions(self) -> List[Tuple[str, str]]:
        """(name, why) of function calls nobody classified as aggregate or
        scalar: recorded by the manager's catalog lookup, or -- offline, with
        no catalog to consult -- every call of a function that is neither
        modelled by sqlglot nor a known built-in of the engine."""
        if self.view.functions_classified:
            return list(self.view.unclassified_functions)
        known = {n for n, _ in self.view.native_aggregates}
        return [
            (c.name, "offline generation: no database connection to consult the catalog")
            for c in unclassified_calls(self.view, self.dialect)
            if c.name not in known
        ]

    def _item_function_names(self, item: SelectItem) -> Set[str]:
        node = self._item_ast(item.raw_expr)
        if node is None:
            return set()
        sg_d = _sqlglot_dialect(self.dialect)
        out: Set[str] = set()
        for f in node.find_all(sqlglot_exp.Func):
            if isinstance(f, sqlglot_exp.Anonymous):
                out.add(str(f.name).upper())
            else:
                out.add(rendered_call_head(f, sg_d))
                out.add(str(f.key).upper())
        return out

    def _has_unclassified_call(self, item: SelectItem) -> bool:
        names = {n for n, _ in self._unclassified_functions()}
        return bool(names) and bool(self._item_function_names(item) & names)

    def _non_algebraic_aggregate_names(self) -> List[str]:
        """Names of the aggregate calls (select list and HAVING) that have no
        algebraic delta rule."""
        sg_d = _sqlglot_dialect(self.dialect)
        exprs = [it.raw_expr for it in self.view.select_items]
        if self.view.having_clause:
            exprs.append(self.view.having_clause)
        names = {
            name
            for raw in exprs
            for call in aggregate_calls(self._item_ast(raw) or sqlglot_exp.Null(), self._native_aggregate_names(), sg_d)
            for name in [call_name(call, sg_d)]
            if isinstance(call, sqlglot_exp.WithinGroup) or name not in _ALGEBRAIC_AGGREGATE_NAMES
        }
        return sorted(names)

    def _relaxed_order_announcement(self) -> Optional[ExactRoutingFallback]:
        """With AGGREGATE_ORDER_NOT_REPRODUCIBLE accepted, the order-sensitive
        aggregates kept on the group/partition-scoped recompute."""
        if AGGREGATE_ORDER_OPT_IN not in set(self.accepted_limitations):
            return None
        relaxed_calls = self._unordered_order_sensitive_aggregates(include_relaxed=True)
        if not relaxed_calls:
            return None
        if self.view.has_window_func and not self.view.group_by_cols:
            relaxed_why = (
                "the tie-breaking or row order of "
                + ", ".join(relaxed_calls) + " follows the order in which "
                "the partition-scoped recompute reads the partition's rows, which can differ "
                "from the live view's. Cost: " + GROUP_RECOMPUTE_COST
            )
        else:
            relaxed_why = (
                "the element order (or, for ANY_VALUE-like aggregates, the selected value) of "
                + ", ".join(relaxed_calls) + " follows the order in which "
                "the scoped recompute reads the group's (or partition's) rows, which can differ "
                "from the live view's. Cost: " + GROUP_RECOMPUTE_COST
            )
        return ExactRoutingFallback(
            ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE,
            Strategy.GROUP_SCOPED_RECOMPUTE,
            "",
            "",
            "",
            tuple(relaxed_calls),
            relaxed_text=relaxed_message(
                Strategy.GROUP_SCOPED_RECOMPUTE,
                relaxed_why,
                "remove AGGREGATE_ORDER_NOT_REPRODUCIBLE from accept_limitations (exact full "
                "refresh), or add an ORDER BY inside the aggregate call (or the window) that is a "
                "total order of the input rows.",
            ),
        )

    def _unrecognized_aggregate_group_fallback(self) -> Optional[ExactRoutingFallback]:
        """Announcement for a group-scoped recompute chosen because of
        aggregates the algebraic compiler does not decompose."""
        relaxed = self._relaxed_order_announcement()
        if relaxed is not None:
            return relaxed
        names = self._non_algebraic_aggregate_names()
        if not names:
            return None
        return ExactRoutingFallback(
            UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE,
            Strategy.GROUP_SCOPED_RECOMPUTE,
            "aggregate(s) " + ", ".join(names) + " have no algebraic delta rule; each "
            "affected group is recomputed with the view's original aggregate.",
            GROUP_RECOMPUTE_COST,
            "create the indexes listed in recommended_base_indexes to keep the recompute "
            "O(rows in the group).",
            tuple(names),
        )

    def _distinct_group_recompute_calls(self) -> List[str]:
        """Formatted DISTINCT aggregate calls (SELECT list and HAVING) that
        cannot be maintained algebraically in this query shape and therefore
        trigger group-scoped recomputation."""
        sg_d = _sqlglot_dialect(self.dialect)
        exprs = [it.raw_expr for it in self.view.select_items]
        if self.view.having_clause:
            exprs.append(self.view.having_clause)
        is_multi_table = len(self.view.joins) > 1
        extra_names = self._native_aggregate_names() | _ALGEBRAIC_AGGREGATE_NAMES
        calls_out: Set[str] = set()
        for raw in exprs:
            ast = self._item_ast(raw)
            if ast is None:
                continue
            for call in aggregate_calls(ast, extra_names, sg_d):
                dist_node: Optional[sqlglot_exp.Distinct] = None
                if isinstance(call.this, sqlglot_exp.Distinct):
                    dist_node = call.this
                else:
                    for arg_e in (call.expressions or ()):
                        if isinstance(arg_e, sqlglot_exp.Distinct):
                            dist_node = arg_e
                            break
                if dist_node is None:
                    continue
                is_filt = isinstance(call.parent, sqlglot_exp.Filter)
                if isinstance(call, sqlglot_exp.VariancePop):
                    disp_name = "VAR_POP"
                elif isinstance(call, sqlglot_exp.Variance):
                    disp_name = "VAR_SAMP"
                elif isinstance(call, sqlglot_exp.LogicalAnd):
                    disp_name = "BOOL_AND"
                elif isinstance(call, sqlglot_exp.LogicalOr):
                    disp_name = "BOOL_OR"
                else:
                    disp_name = call_name(call, sg_d)
                if (
                    not is_multi_table
                    and not is_filt
                    and disp_name in _ALGEBRAIC_SINGLE_TABLE_DISTINCT_NAMES
                ):
                    continue
                if dist_node.expressions:
                    arg_sql = ", ".join(a.sql(dialect=sg_d) for a in dist_node.expressions)
                elif dist_node.this is not None:
                    arg_sql = dist_node.this.sql(dialect=sg_d)
                else:
                    arg_sql = ""
                rendered = f"{disp_name}(DISTINCT {arg_sql})"
                if is_filt and call.parent is not None:
                    filt_cond = call.parent.args.get("expression")
                    if isinstance(filt_cond, sqlglot_exp.Expr):
                        rendered = f"{rendered} FILTER ({filt_cond.sql(dialect=sg_d)})"
                calls_out.add(rendered)
        return sorted(calls_out)

    def _distinct_aggregate_group_fallback(self) -> Optional[ExactRoutingFallback]:
        """Announcement for a group-scoped recompute chosen because of
        DISTINCT aggregates that have no algebraic delta rule in this shape."""
        calls = self._distinct_group_recompute_calls()
        if not calls:
            return None
        return ExactRoutingFallback(
            DISTINCT_AGGREGATE_GROUP_RECOMPUTE,
            Strategy.GROUP_SCOPED_RECOMPUTE,
            "DISTINCT aggregate(s) " + ", ".join(calls) + " have no algebraic delta rule in "
            "this query shape; each affected group is recomputed with the view's original "
            "aggregate.",
            GROUP_RECOMPUTE_COST,
            "create the indexes listed in recommended_base_indexes to keep the recompute "
            "O(rows in the group).",
            tuple(calls),
        )

    def _unrecognized_aggregate_full_refresh_fallback(self) -> Optional[ExactRoutingFallback]:
        """Announcement for an ungrouped view (or a shape outside the group
        recompute) with aggregates that have no algebraic delta rule."""
        names = self._non_algebraic_aggregate_names()
        if not names:
            return None
        if self.view.group_by_cols:
            why = (
                " have no algebraic delta rule and the view's top-level ORDER BY/LIMIT needs the "
                "whole result, so its groups are not recomputed separately."
            )
            change = "drop the top-level ORDER BY/LIMIT (order when reading the view) to enable the group-scoped recompute."
        else:
            why = " have no algebraic delta rule and the view has no plain GROUP BY whose groups could be recomputed separately."
            change = "no change is needed for an exact result."
        return ExactRoutingFallback(
            UNRECOGNIZED_AGGREGATE_FULL_REFRESH,
            Strategy.FULL_REFRESH,
            "aggregate(s) " + ", ".join(names) + why,
            FULL_REFRESH_COST,
            change,
            tuple(names),
        )

    def _routes_unrecognized_to_full_refresh(self) -> bool:
        """Whether a view with aggregates lacking an algebraic rule reaches
        the full refresh for its shape (no plain GROUP BY, or a top-level
        ORDER BY/LIMIT over the groups) rather than for a fallback above."""
        v = self.view
        if v.has_window_func:
            return False
        if not v.group_by_cols:
            return True
        return v.has_limit_or_order and not v.has_cte and not v.has_compound_set_op

    def _exact_routing_fallback_for(self, strategy: MaintenanceStrategy) -> Optional[ExactRoutingFallback]:
        """The routing fallback announced for the selected strategy, if any."""
        if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
            fb = self._exact_full_refresh_fallback()
            if fb is None and self._routes_unrecognized_to_full_refresh():
                fb = self._unrecognized_aggregate_full_refresh_fallback()
            return fb
        if strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA:
            if self._alg_mode == "window_partition":
                return self._relaxed_order_announcement()
            return (
                self._unrecognized_aggregate_group_fallback()
                or self._distinct_aggregate_group_fallback()
            )
        return None

    def _exact_routing_diagnostics(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """matview.diagnostics records for the routing fallback (emitted at
        registration and listed in plan.strategy_diagnostics)."""
        fb = self._exact_routing_fallback_for(strategy)
        if fb is None:
            return ()
        return (
            Diagnostic(
                code=fb.code,
                severity=DiagnosticSeverity.WARNING if fb.relaxed_text else DiagnosticSeverity.INFO,
                view=self.logical_view_name,
                strategy=fb.strategy,
                columns=(),
                expressions=fb.expressions,
                message=fb.message(),
                details={"maintenance_strategy": strategy.value},
            ),
        )

    # ---------------------------------------------------------- FROM shapes
    def _enforce_from_shape_columns(self) -> None:
        """Refuse output columns a parenthesized join or a function in ``FROM``
        leaves unknown: ``*`` over them is not expanded into columns, and only
        PostgreSQL itself knows what a function in ``FROM`` returns."""
        v = self.view
        try:
            root = parse_sql_ast(v.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return  # Nothing of the shape is known.
        if self.dialect == Dialect.SQLITE:
            pragma = next(pragma_items(root, self._schemas_lower.keys()), None)
            if pragma is not None:
                raise UnsupportedMaterializedViewError(
                    f"View '{self.logical_view_name}' reads {pragma}, which reports schema or connection "
                    "state that no table write changes, so no maintenance strategy can keep it equal. "
                    "Keep the value in a table of your own and read that table."
                )
        from_function = reads_from_function(v.raw_select_sql, self.dialect)
        if not from_function and not has_parenthesized_join(root):
            return
        stars = [it.raw_expr for it in v.select_items if _is_star_item(self._item_ast(it.raw_expr))]
        if stars:
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}': {stars[0]!r} over a parenthesized join or a function in "
                f"FROM is not expanded into columns. List the columns explicitly."
            )
        if not from_function or self.dialect != Dialect.POSTGRES:
            return
        server = dict(v.native_result_types)
        unknown = [it for it in v.select_items if it.alias.lower() not in server and not self._typed_by_text(it, root)]
        if unknown:
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}': the type of {unknown[0].raw_expr!r} is not known without "
                f"asking the server, because the view calls a function in FROM. Register it through "
                f"MaterializedViewManager on a live connection, or cast each such column "
                f"(CAST({unknown[0].raw_expr} AS <type>)) and qualify table columns with their table."
            )

    def _pg_server_typed_every_column(self) -> bool:
        """Whether a view with a function in ``FROM`` on PostgreSQL has the
        server's type for each of its output columns."""
        if self.dialect != Dialect.POSTGRES or not reads_from_function(self.view.raw_select_sql, self.dialect):
            return False
        server = dict(self.view.native_result_types)
        return all(it.alias.lower() in server for it in self.view.select_items)

    def _typed_by_text(self, item: SelectItem, root: sqlglot_exp.Expr) -> bool:
        """Whether the type of ``item`` is fixed by the query text and the
        schema alone: a cast, ``COUNT``, or a column qualified by a table of
        the outermost ``FROM`` that declares it."""
        node = self._item_ast(item.raw_expr)
        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Alias)):
            node = node.this
        if isinstance(node, (sqlglot_exp.Cast, sqlglot_exp.Count)):
            return True
        if not isinstance(node, sqlglot_exp.Column) or not node.table or node.args.get("db"):
            return False
        if not isinstance(root, sqlglot_exp.Select) or _with_clause(root) is not None:
            return False
        from_ = root.args.get("from_") or root.args.get("from")
        items = ([from_.this] if from_ is not None else []) + [j.this for j in root.args.get("joins") or ()]
        for source in (member for it in items for member in group_members(it)):
            if source.alias_or_name.lower() == node.table.lower():
                if not isinstance(source, sqlglot_exp.Table) or is_function_item(source):
                    return False
                schema = self._schemas_lower.get(source.name.lower())
                return schema is not None and node.name.lower() in {c.lower() for c in schema.columns}
        return False

    # ---------------------------------------------------------------- types
    def _exact_routing_storage_type(self, item: SelectItem) -> Optional[str]:
        """Backing-column type for an item that contains an unrecognized
        aggregate (or an opaque call in a grouped view), or None when the
        regular inference applies. Raises when the native result type cannot
        be determined on PostgreSQL/MySQL: storing it with a guessed type
        would change the view's result type."""
        server_t = self._server_result_storage_type(item)
        if server_t is not None:
            return server_t
        scalar_t = self._native_scalar_storage_type(item)
        if scalar_t is not None:
            return scalar_t
        if self.dialect == Dialect.SQLITE:
            return None
        if self._has_unclassified_call(item):
            derived = self._routed_expr_storage_type(self._item_ast(item.raw_expr), allow_aggregate=True)
            if derived is None:
                raise UnsupportedMaterializedViewError(
                    f"Cannot determine the native result type of {item.raw_expr!r} (column {item.alias!r}) "
                    f"on {self.dialect.value} without asking the server; storing it with a guessed type "
                    f"would change the view's result. Wrap the expression in an explicit CAST(... AS <type>)."
                )
            return derived
        is_opaque = not item.is_aggregate and any(
            o.alias == item.alias and o.raw_expr == item.raw_expr for o in self._opaque_grouped_items()
        )
        pg_array_agg = self.dialect == Dialect.POSTGRES and item.agg_func == AggFunc.ARRAY_AGG
        if not is_opaque and not pg_array_agg and not self._has_unrecognized_aggregate(item):
            return None
        node = self._item_ast(item.raw_expr)
        resolved = self._routed_expr_storage_type(node, allow_aggregate=not is_opaque)
        if resolved is None:
            raise UnsupportedMaterializedViewError(
                f"Cannot determine the native result type of {item.raw_expr!r} (column {item.alias!r}) "
                f"on {self.dialect.value}; storing it with a guessed type would change the view's "
                f"result. Wrap the expression in an explicit CAST(... AS <type>)."
            )
        return resolved

    def _server_result_storage_type(self, item: SelectItem) -> Optional[str]:
        """The server-reported type of an item calling a function sqlglot does
        not model (matview.native_functions.probe_result_types)."""
        if self.dialect == Dialect.SQLITE or not self.view.native_result_types:
            return None
        native_t = dict(self.view.native_result_types).get(item.alias.lower())
        if native_t is None:
            return None
        node = self._item_ast(item.raw_expr)
        # An unclassified call forces a full refresh of the original query,
        # which stores what the server computes. PostgreSQL format_type()
        # describes every output exactly; MySQL/MariaDB metadata is exact only
        # for the protocol types decoded below (not character lengths/collations).
        all_server = self.dialect == Dialect.POSTGRES and (
            bool(self.view.unclassified_functions) or reads_from_function(self.view.raw_select_sql, self.dialect)
        )
        mysql_server_type_is_complete = (
            self.dialect == Dialect.MYSQL
            and bool(self.view.unclassified_functions)
            and _mysql_metadata_type_is_complete(native_t)
        )
        if not all_server and not mysql_server_type_is_complete and (
            node is None or (node.find(sqlglot_exp.Anonymous) is None and not self._has_unclassified_call(item))
        ):
            return None
        # Verbatim: the server's own spelling is valid DDL (PostgreSQL
        # format_type, MySQL SHOW COLUMNS) and keeps modifiers such as UNSIGNED.
        return native_t if self.dialect == Dialect.POSTGRES else native_t.upper()

    def _native_scalar_storage_type(self, item: SelectItem) -> Optional[str]:
        """Native result type of a non-aggregate item that is one call of a
        scalar function classified through the engine catalog."""
        if item.is_aggregate or not self.view.native_scalar_types:
            return None
        node = self._item_ast(item.raw_expr)
        while isinstance(node, sqlglot_exp.Paren):
            node = node.this
        if isinstance(node, sqlglot_exp.Dot) and isinstance(node.expression, sqlglot_exp.Anonymous):
            node = node.expression
        if not isinstance(node, sqlglot_exp.Anonymous):
            return None
        native_t = dict(self.view.native_scalar_types).get(f"{str(node.name).upper()}/{len(node.expressions)}")
        if native_t is None:
            return None
        if native_t == "BLOB" or self.dialect == Dialect.POSTGRES:
            # PostgreSQL: format_type's spelling is valid DDL as is (quoted
            # enum names, unbounded "character varying").
            return native_t
        return self._normalize_dialect_type(native_t)

    def _routed_expr_storage_type(self, node: Optional[sqlglot_exp.Expr], *, allow_aggregate: bool) -> Optional[str]:
        """Native type of a routed select expression, or None when it is not
        modelled: an aggregate call, a CAST, PostgreSQL ``COALESCE(<expr>,
        '<literal>' | NULL)``, or a ``CASE`` whose non-NULL results all resolve
        to the same type (PostgreSQL/MySQL resolve a CASE of one type to it)."""
        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Filter)):
            # AGG(...) FILTER (WHERE ...) has the aggregate's type.
            node = node.this
        if (
            self.dialect == Dialect.POSTGRES
            and isinstance(node, sqlglot_exp.Column)
            and not isinstance(node.this, sqlglot_exp.Identifier)
            and isinstance(node.this, sqlglot_exp.Expr)
            and (node.table or "").lower() == "pg_catalog"
        ):
            node = node.this
            while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Filter)):
                node = node.this
        if (
            self.dialect == Dialect.POSTGRES
            and isinstance(node, sqlglot_exp.Dot)
            and isinstance(node.this, (sqlglot_exp.Identifier, sqlglot_exp.Column))
            and node.this.name.lower() == "pg_catalog"
            and isinstance(node.expression, sqlglot_exp.Expr)
        ):
            node = node.expression
        if node is None:
            return None
        if isinstance(node, sqlglot_exp.Cast):
            to = node.args.get("to")
            if isinstance(to, sqlglot_exp.DataType):
                return self._normalize_dialect_type(to.sql(dialect=_sqlglot_dialect(self.dialect)))
            return None
        if (
            self.dialect == Dialect.POSTGRES
            and isinstance(node, sqlglot_exp.Coalesce)
            and isinstance(node.this, sqlglot_exp.Expr)
        ):
            # PostgreSQL: untyped string literals and NULLs adopt the common type
            # of the typed arguments; all typed arguments must resolve to the same
            # canonical type (e.g. COALESCE(NULL, json_agg(x), '[]'::json) -> JSON).
            def _norm_pg_t(dt_s: str) -> str:
                s_c = strip_type_collation(dt_s, Dialect.POSTGRES).strip().upper()
                return {
                    "INT": "INTEGER",
                    "INT4": "INTEGER",
                    "INT2": "SMALLINT",
                    "INT8": "BIGINT",
                    "FLOAT4": "REAL",
                    "FLOAT8": "DOUBLE PRECISION",
                    "BOOL": "BOOLEAN",
                    "DECIMAL": "NUMERIC",
                    "DEC": "NUMERIC",
                    "INT[]": "INTEGER[]",
                    "INT4[]": "INTEGER[]",
                }.get(s_c, s_c)

            resolved_args: List[str] = []
            ok_all = True
            for e in [node.this, *list(node.expressions or ())]:
                if not isinstance(e, sqlglot_exp.Expr):
                    continue
                if isinstance(e, sqlglot_exp.Null) or (isinstance(e, sqlglot_exp.Literal) and e.is_string):
                    continue
                et = self._routed_expr_storage_type(e, allow_aggregate=allow_aggregate)
                if et is None:
                    e_sql = e.sql(dialect="postgres")
                    c_def = self._lookup_col_def(e_sql)
                    if c_def is not None:
                        et = self._normalize_dialect_type(c_def.data_type)
                    else:
                        et = self._infer_ast_expr_storage_type(e_sql)
                if et is None:
                    ok_all = False
                    break
                resolved_args.append(et)
            if ok_all and resolved_args:
                norms = {_norm_pg_t(t) for t in resolved_args}
                if len(norms) == 1:
                    res = resolved_args[0]
                    if self._pg_type_supports_collation(res):
                        coal_coll = self._infer_pg_expr_collation(node.sql(dialect="postgres"))
                        base_no_coll = strip_type_collation(res, Dialect.POSTGRES).strip()
                        res = f"{base_no_coll}{coal_coll}" if coal_coll else base_no_coll
                    return res
        if isinstance(node, sqlglot_exp.Case):
            results = [i.args.get("true") for i in node.args.get("ifs") or ()] + [node.args.get("default")]
            types = {
                self._routed_expr_storage_type(r, allow_aggregate=allow_aggregate)
                for r in results
                if isinstance(r, sqlglot_exp.Expr) and not isinstance(r, sqlglot_exp.Null)
            }
            return types.pop() if len(types) == 1 and None not in types else None
        if allow_aggregate:
            calls = aggregate_calls(node, self._native_aggregate_names(), _sqlglot_dialect(self.dialect))
            if len(calls) == 1 and calls[0] is node:
                return self._aggregate_call_storage_type(node)
        return None

    def _arg_storage_type(self, arg: Optional[sqlglot_exp.Expr]) -> Optional[str]:
        if arg is None:
            return None
        while isinstance(arg, (sqlglot_exp.Paren, sqlglot_exp.Order, sqlglot_exp.Ordered, sqlglot_exp.Distinct)):
            exprs = arg.expressions if isinstance(arg, sqlglot_exp.Distinct) else [arg.this]
            nxt = exprs[0] if exprs else None
            if not isinstance(nxt, sqlglot_exp.Expr):
                return None
            arg = nxt
        sql = arg.sql(dialect=_sqlglot_dialect(self.dialect))
        if isinstance(arg, sqlglot_exp.Func):
            fn_up = call_name(arg, _sqlglot_dialect(self.dialect))
            if fn_up in _PG_RANGE_TO_MULTIRANGE and self.dialect == Dialect.POSTGRES:
                return fn_up
        c_def = self._lookup_col_def(sql)
        if c_def is not None:
            arg_t: Optional[str] = self._normalize_dialect_type(c_def.data_type)
        else:
            arg_t = self._infer_ast_expr_storage_type(sql)
        if arg_t is not None and self.dialect == Dialect.POSTGRES:
            # A column's COLLATE clause is not part of the type name (an array
            # of it is declared "varchar[]", not 'varchar COLLATE "C"[]').
            arg_t = _pg_drop_typmod(strip_type_collation(arg_t, Dialect.POSTGRES))
        return arg_t

    def _aggregate_call_storage_type(self, call: sqlglot_exp.Expr) -> Optional[str]:
        if (
            self.dialect == Dialect.POSTGRES
            and isinstance(call, sqlglot_exp.Dot)
            and isinstance(call.this, (sqlglot_exp.Identifier, sqlglot_exp.Column))
            and call.this.name.lower() == "pg_catalog"
            and isinstance(call.expression, sqlglot_exp.Expr)
        ):
            call = call.expression
        name = call_name(call, _sqlglot_dialect(self.dialect))
        native = dict(self.view.native_aggregates)
        if isinstance(call, sqlglot_exp.Anonymous) and name in native:
            native_t = native[name]
            if not native_t:
                return None
            return native_t if self.dialect == Dialect.POSTGRES else self._normalize_dialect_type(native_t)
        raw_up = call.sql(dialect=_sqlglot_dialect(self.dialect)).upper()
        if " RETURNING " in f" {raw_up} ":
            return None
        if isinstance(call, sqlglot_exp.WithinGroup):
            order = call.args.get("expression")
            keys = order.expressions if isinstance(order, sqlglot_exp.Order) else []
            key_t = self._arg_storage_type(keys[0]) if len(keys) == 1 else None
            fraction = call.this.this if isinstance(call.this, sqlglot_exp.Func) else None
            is_array = isinstance(fraction, sqlglot_exp.Array) or (
                isinstance(fraction, sqlglot_exp.Cast)
                and isinstance(fraction.args.get("to"), sqlglot_exp.DataType)
                and fraction.args["to"].is_type(sqlglot_exp.DataType.Type.ARRAY)
            )
            if self.dialect != Dialect.POSTGRES:
                return None
            if name in ("RANK", "DENSE_RANK"):
                return "BIGINT"
            if name in ("PERCENT_RANK", "CUME_DIST"):
                return "DOUBLE PRECISION"
            if name == "PERCENTILE_CONT":
                base = "INTERVAL" if key_t and key_t.upper().startswith("INTERVAL") else "DOUBLE PRECISION"
                return base + "[]" if is_array else base
            if name in ("PERCENTILE_DISC", "MODE") and key_t:
                return key_t + "[]" if is_array and name == "PERCENTILE_DISC" else key_t
            return None
        first = call.this if isinstance(call.this, sqlglot_exp.Expr) else (call.expressions[0] if call.expressions else None)
        if name == "ANY_VALUE":
            arg_t = self._arg_storage_type(first)
            if self.dialect == Dialect.MYSQL and arg_t is not None and _is_mysql_signed_int_type_text(arg_t):
                return "BIGINT"  # native: MySQL 8.4/9.x ANY_VALUE(int column) is BIGINT
            return arg_t
        if self.dialect == Dialect.MYSQL:
            if name in ("JSON_ARRAYAGG", "JSON_OBJECTAGG"):
                return "JSON"
            if name == "GROUPING":
                return "BIGINT"  # native: MySQL 8.4/9.x GROUPING() is BIGINT
            return None
        if self.dialect != Dialect.POSTGRES:
            return None
        if name.startswith("JSONB_"):
            return "JSONB"
        if name.startswith("JSON_") or name in ("JSON_ARRAYAGG", "JSON_OBJECTAGG"):
            return "JSON"
        if name == "XMLAGG":
            return "XML"
        if name in _PG_FLOAT8_AGGREGATES:
            return "DOUBLE PRECISION"
        if name == "REGR_COUNT":
            return "BIGINT"
        if name == "GROUPING":
            return "INTEGER"
        if name in ("RANGE_AGG", "RANGE_INTERSECT_AGG"):
            arg_t = (self._arg_storage_type(first) or "").upper()
            if name == "RANGE_INTERSECT_AGG":
                return arg_t or None
            return _PG_RANGE_TO_MULTIRANGE.get(arg_t) or (arg_t if arg_t.endswith("MULTIRANGE") else None)
        if name == "ARRAY_AGG":
            arg_t = self._arg_storage_type(first)
            if not arg_t:
                return None
            arr_t = arg_t if arg_t.endswith("[]") else arg_t + "[]"
            if first is not None and self._pg_type_supports_collation(arr_t):
                elem_node: Optional[sqlglot_exp.Expr] = first
                while isinstance(elem_node, (sqlglot_exp.Paren, sqlglot_exp.Order, sqlglot_exp.Ordered, sqlglot_exp.Distinct)):
                    exprs = elem_node.expressions if isinstance(elem_node, sqlglot_exp.Distinct) else [elem_node.this]
                    nxt = exprs[0] if exprs else None
                    elem_node = nxt if isinstance(nxt, sqlglot_exp.Expr) else None
                if elem_node is not None:
                    coll = self._infer_pg_expr_collation(elem_node.sql(dialect="postgres"))
                    if coll:
                        arr_t = f"{arr_t}{coll}"
            return arr_t
        return None


_INTEGER_TYPE_NAMES = frozenset({
    "TINYINT", "SMALLINT", "MEDIUMINT", "INT", "BIGINT",
    "TINYINTEGER", "SMALLINTEGER", "MEDIUMINTEGER", "INTEGER", "BIGINTEGER",
    "INT2", "INT4", "INT8", "SERIAL", "SMALLSERIAL", "BIGSERIAL",
})
_MYSQL_SIGNED_INT_TYPE_NAMES = frozenset({"TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER"})


def _is_integer_type_text(type_text: str, dialect: Dialect) -> bool:
    """An integer type (any width, any type modifier, MySQL ``UNSIGNED`` allowed),
    not an array and without a collation."""
    tt = parse_type_text(type_text, dialect)
    if tt is None or tt.qualified or tt.array_dims or tt.collation is not None:
        return False
    words = tt.words
    return words[0] in _INTEGER_TYPE_NAMES and (len(words) == 1 or words[1:] == ("UNSIGNED",))


def _is_pg_plain_text_type(type_text: str) -> bool:
    """PostgreSQL ``text``/``varchar``/``character varying`` (any length), not an
    array and without an explicit COLLATE."""
    tt = parse_type_text(type_text, Dialect.POSTGRES)
    if tt is None or tt.qualified or tt.array_dims or tt.collation is not None:
        return False
    return tt.words in (("TEXT",), ("VARCHAR",), ("CHARACTER", "VARYING"))


def _is_mysql_signed_int_type_text(type_text: str) -> bool:
    """MySQL ``TINYINT``..``INT`` with at most a display width (signed, no ``ZEROFILL``)."""
    tt = parse_type_text(type_text, Dialect.MYSQL)
    if tt is None or tt.qualified or tt.modifiers or tt.array_dims or tt.collation is not None:
        return False
    if tt.params is not None and (len(tt.params) != 1 or not tt.params_are_ints):
        return False
    return tt.head_words in tuple((n,) for n in _MYSQL_SIGNED_INT_TYPE_NAMES)


def _pg_drop_typmod(type_sql: str) -> str:
    """PostgreSQL polymorphic aggregates (ANY_VALUE, mode(), percentile_disc,
    ARRAY_AGG, ...) return their argument's type without its modifier
    (native: percentile_disc over numeric(10,2) is unconstrained numeric), so
    the backing column drops it too. Values keep their own scale/length.
    ``char(n)`` becomes ``bpchar`` (a bare ``char`` means ``char(1)``); a
    ``bit(n)`` keeps its modifier (a bare ``bit`` means ``bit(1)``). Array
    bounds are not part of a PostgreSQL type (``int[3]`` is ``int[]``)."""
    tt = parse_type_text(type_sql, Dialect.POSTGRES)
    if tt is None or tt.collation is not None:
        return type_sql
    dims = "[]" * tt.array_dims
    if tt.head_words[0] == "INTERVAL":
        return "INTERVAL" + dims
    if tt.params is None or not tt.flat_params or not tt.plain_head:
        return type_sql
    if tt.modifiers not in ((), ("WITH", "TIME", "ZONE"), ("WITHOUT", "TIME", "ZONE")):
        return type_sql
    up = tt.name
    if up in ("BIT", "BIT VARYING", "VARBIT"):
        return type_sql
    base = "BPCHAR" if up in ("CHAR", "CHARACTER", "BPCHAR") else tt.head
    tz_tail = "".join(" " + w for w in tt.modifiers)
    return f"{base}{tz_tail}{dims}"


def _is_star_item(node: Optional[sqlglot_exp.Expr]) -> bool:
    while isinstance(node, sqlglot_exp.Alias):
        node = node.this
    return isinstance(node, sqlglot_exp.Star) or (
        isinstance(node, sqlglot_exp.Column) and isinstance(node.this, sqlglot_exp.Star)
    )


def _with_clause(select: sqlglot_exp.Expr) -> Optional[sqlglot_exp.Expr]:
    return select.args.get("with_") or select.args.get("with")
