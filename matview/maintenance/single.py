"""Tier 1A: Single-table O(1) algebraic delta maintenance rules."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot.errors import SqlglotError

from ..bound_sql import CHUNK_LOWER, CHUNK_UPPER, BoundSQL, Slot, bound_sql, sqlite_placeholder
from ..dialects.templates import SCRIPT_CHUNK_BOUNDS, SCRIPT_SQLITE_FOLDED_UPPER
from .._host import MixinHost
from ..dialects.emitters import _build_backing_col_map
from ..dialects.pg_statement import SIGN, PgAggregateSpec, PgDeltaSource, PgStatementBracket
from ..engines import (
    AggFunc,
    Dialect,
    _sqlglot_dialect,
)
from ..logical_ir import (
    IncrementalBackfillSpec,
    MaterializedViewPlan,
    SelectItem,
    TableSchema,
)
from ..sql_frontend import (
    _fresh_internal_prefix,
    _is_simple_column_expr,
    _is_word_or_ident_token,
    _parse_index_col_ast,
    _sanitize_ident,
    _split_top_level,
    _sqlite_type_affinity,
    _strip_outer_ident_quotes,
    _tokenize_sql,
    _unquote_ident,
    parse_sql_ast,
)
from ..sql_type_text import parse_type_text

# PostgreSQL integer column types (as written in DDL, aliases included).
_PG_INTEGER_TYPES = tuple(
    (name,) for name in ("SMALLINT", "INTEGER", "INT", "INT2", "INT4", "INT8", "BIGINT", "SMALLSERIAL", "SERIAL",
                         "SERIAL2", "SERIAL4", "SERIAL8", "BIGSERIAL")
)


class Tier1SingleMixin(MixinHost):
    def _effective_agg_value_expr(
        self, item: SelectItem, record_prefix: Optional[str] = None
    ) -> str:
        arg_e = item.arg_expr or "1"
        if arg_e.strip() == "*":
            arg_e = "1"
        rewritten_arg = (
            self._rewrite_expr_for_record(arg_e, record_prefix)
            if (record_prefix or self._alg_mode in ("single", "distinct"))
            else arg_e
        )
        if self.dialect == Dialect.SQLITE and item.agg_func in (AggFunc.BIT_AND, AggFunc.BIT_OR, AggFunc.BIT_XOR):
            # SQLite's bitwise operators coerce their operands to INTEGER (TEXT 'abc' -> 0,
            # REAL 2.5 -> 2); a group's first value is stored as the aggregate seed, so
            # coerce it the same way instead of storing the raw value.
            rewritten_arg = f"(({rewritten_arg}) & -1)"
        if item.filter_where:
            rewritten_f = (
                self._rewrite_expr_for_record(item.filter_where, record_prefix)
                if (record_prefix or self._alg_mode in ("single", "distinct"))
                else item.filter_where
            )
            return f"CASE WHEN ({rewritten_f}) THEN ({rewritten_arg}) ELSE NULL END"
        return rewritten_arg


    def _sql_backfill_agg_expr(self, item: SelectItem, *, native_sum: bool = False) -> str:
        """The aggregate expression used to (re)compute a stored value.

        On SQLite a stored (non-DISTINCT) SUM uses `_sqlite_nonraising_sum_sql`,
        which may return the UNRESOLVED marker (see `_sqlite_resolved_sum_sql`);
        ``native_sum`` returns the plain native SUM instead (it raises where the
        original view would).
        """
        eff = self._effective_agg_value_expr(item, record_prefix=None)
        dist = "DISTINCT " if item.is_distinct else ""
        if self._is_sqlite_resolved_sum(item) and not native_sum:
            if item.is_distinct:
                return self._sqlite_nonraising_distinct_sum_sql(eff)
            return self._sqlite_nonraising_sum_sql(eff)
        if item.agg_func == AggFunc.COUNT_STAR:
            if item.filter_where:
                return f"COUNT({eff})"
            return "COUNT(*)"
        if item.agg_func == AggFunc.COUNT_COL:
            return f"COUNT({dist}{eff})"
        if item.agg_func == AggFunc.SUM:
            return f"SUM({dist}{eff})"
        if item.agg_func == AggFunc.TOTAL:
            if self.dialect == Dialect.SQLITE:
                return f"TOTAL({dist}{eff})"
            return f"COALESCE(1.0 * SUM({dist}{eff}), 0.0)"
        if item.agg_func == AggFunc.AVG:
            # Preserve the argument's SQL type: MySQL AVG(exact) returns
            # DECIMAL, PostgreSQL AVG(integer/numeric) returns NUMERIC, while
            # approximate arguments remain floating-point. Multiplying by 1.0
            # would silently convert MySQL exact AVG into DOUBLE.
            return f"AVG({dist}{eff})"
        if item.agg_func == AggFunc.MIN:
            return f"MIN({eff})"
        if item.agg_func == AggFunc.MAX:
            return f"MAX({eff})"
        if item.agg_func in (
            AggFunc.VAR_POP,
            AggFunc.VAR_SAMP,
            AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP,
        ):
            if self.dialect in (Dialect.POSTGRES, Dialect.MYSQL):
                assert item.agg_func is not None
                fn_s = item.agg_func.value
                return f"{fn_s}({dist}{eff})"
            if item.is_distinct:
                raise AssertionError(
                    "SQLite DISTINCT statistical aggregates must use _sq_distinct_agg_expr (Tier 2/3), "
                    "not _sql_backfill_agg_expr."
                )
            prefix = _fresh_internal_prefix(
                [self.raw_view.raw_select_sql, eff],
                [col for ts in self._schemas_lower.values() for col in ts.columns],
                read=_sqlglot_dialect(self.dialect),
            )
            return self._sqlite_exact_stat_sql(
                eff,
                is_sample=item.agg_func in (AggFunc.VAR_SAMP, AggFunc.STDDEV_SAMP),
                is_stddev=item.agg_func in (AggFunc.STDDEV_POP, AggFunc.STDDEV_SAMP),
                prefix=prefix,
            )
        if item.agg_func in (AggFunc.BIT_AND, AggFunc.BIT_OR, AggFunc.BIT_XOR):
            if self.dialect in (Dialect.POSTGRES, Dialect.MYSQL):
                assert item.agg_func is not None
                if self.dialect == Dialect.MYSQL:
                    return f"(CASE WHEN COUNT({dist}{eff}) = 0 THEN NULL ELSE {item.agg_func.value}({dist}{eff}) END)"
                return f"{item.agg_func.value}({dist}{eff})"
            if item.agg_func == AggFunc.BIT_AND:
                return self._sqlite_bit_or_tree([f"(MIN((({eff}) >> {b}) & 1) << {b})" for b in range(64)])
            if item.agg_func == AggFunc.BIT_OR:
                return self._sqlite_bit_or_tree([f"(MAX((({eff}) >> {b}) & 1) << {b})" for b in range(64)])
            return self._sqlite_bit_or_tree([f"((SUM((({eff}) >> {b}) & 1) & 1) << {b})" for b in range(64)])
        if item.agg_func == AggFunc.BOOL_AND:
            if self.dialect == Dialect.POSTGRES:
                return f"BOOL_AND({dist}{eff})"
            return f"(CASE WHEN COUNT({eff}) = 0 THEN NULL WHEN MIN(CASE WHEN ({eff}) IS NULL THEN NULL WHEN ({eff}) THEN 1 ELSE 0 END) = 1 THEN 1 ELSE 0 END)"
        if item.agg_func == AggFunc.BOOL_OR:
            if self.dialect == Dialect.POSTGRES:
                return f"BOOL_OR({dist}{eff})"
            return f"(CASE WHEN COUNT({eff}) = 0 THEN NULL WHEN MAX(CASE WHEN ({eff}) IS NULL THEN NULL WHEN ({eff}) THEN 1 ELSE 0 END) = 1 THEN 1 ELSE 0 END)"
        return item.raw_expr

    # ------------------------------------------------------------------
    # SQLite exact SUM/TOTAL/AVG maintenance
    # ------------------------------------------------------------------
    # SQLite's SUM/TOTAL/AVG accumulate integer inputs exactly (int64) and
    # switch to binary floating point (Kahan-Babuska-Neumaier) as soon as one
    # non-integer value is seen. An add/retract fold over REAL values is not
    # equivalent: the maintained value depends on the history of values that
    # were added and later removed (e.g. 1e16 + 1.5 - 1e16 == 2.0, not 1.5).
    # Every SQLite column can hold REAL values regardless of its declared type.
    #
    # Each non-DISTINCT SUM/TOTAL/AVG argument therefore gets a hidden
    # "approximate count" column: the number of non-NULL values in the group
    # whose storage class is not INTEGER. While it is zero and the delta values
    # are integers, the fold is exact integer arithmetic (equal to the native
    # aggregate). Otherwise the affected group is recomputed from the base
    # table with the same native aggregate as the original view.
    _SQLITE_EXACT_FLOAT_LIMIT = "4503599627370496.0"  # 2**52
    _SQLITE_DIRTY_COL = "__mv_fold_dirty"

    def _sqlite_exact_sum_enabled(self) -> bool:
        return self.dialect == Dialect.SQLITE and self._alg_mode in ("single", "distinct")

    def _sqlite_folds_aggregate(self, item: SelectItem) -> bool:
        """Whether a SUM/TOTAL/AVG is maintained by the guarded fold (exact
        integer arithmetic under the saturated bounds and the approximate-value
        counter, a native recompute otherwise). Every non-DISTINCT one is; of the
        DISTINCT aggregates only SUM is: the fold adds a value when it becomes
        distinct in its group and subtracts it when its last row leaves, and
        TOTAL/AVG(DISTINCT) are recomputed natively on every write."""
        return not item.is_distinct or item.agg_func == AggFunc.SUM

    def _sqlite_distinct_aggregate_wants_value_order(self) -> bool:
        """Whether the original view's ``agg(DISTINCT x)`` loop may read the rows
        in the order of an index on ``x``. SQLite asks the planner for that only
        when the query has no GROUP BY and a single aggregate function (it then
        feeds the DISTINCT from the index); with a GROUP BY or a second
        aggregate the loop is the plain scan. (Aggregates only in a HAVING clause
        are not counted.)"""
        if self._effective_group_by_exprs:
            return False
        calls = {
            (it.agg_func, it.arg_expr, it.is_distinct, it.filter_where)
            for it in self.view.select_items
            if it.is_aggregate
        }
        return len(calls) == 1

    def _sqlite_distinct_sum_resolved_sql(
        self,
        item: SelectItem,
        corr_ref: str,
        *,
        processed_only: bool,
        stored_keys: bool = False,
    ) -> str:
        """Exact non-raising ``SUM(DISTINCT ...)`` over one group.

        SQLite adds the first occurrence of each value, in the scan order of
        the aggregate's own loop, and keeps the storage class of that first
        occurrence (``1`` vs ``1.0``). The replay reads the rows the way that
        loop does (`_sqlite_distinct_aggregate_wants_value_order`: ``SELECT
        DISTINCT`` takes the same index, a plain read does not), numbers them in
        arrival order, blanks every repeat of a value (a NULL adds nothing) and
        hands the rows, still in arrival order, to the resolver of the plain SUM.
        """
        eff = self._effective_agg_value_expr(item, record_prefix=None)
        if self._sqlite_distinct_aggregate_wants_value_order():
            read = self._build_native_group_recompute(
                f"DISTINCT ({eff}) AS __mv_raw", corr_ref, processed_only=processed_only, stored_keys=stored_keys
            )
            arrival = f"(SELECT __mv_raw, ROW_NUMBER() OVER () AS __mv_rn FROM {read})"
        else:
            arrival = self._build_native_group_recompute(
                f"({eff}) AS __mv_raw, ROW_NUMBER() OVER () AS __mv_rn",
                corr_ref,
                processed_only=processed_only,
                stored_keys=stored_keys,
            )
        firsts = (
            "(SELECT __mv_raw, __mv_rn, "
            "ROW_NUMBER() OVER (PARTITION BY __mv_raw ORDER BY __mv_rn) AS __mv_k "
            f"FROM {arrival})"
        )
        first_only = "(CASE WHEN __mv_k = 1 THEN __mv_raw END)"
        return self._sqlite_sum_resolver_sql(
            f"(SELECT {self._sqlite_sum_resolver_input(first_only)}, __mv_rn FROM {firsts})",
            order_by="__mv_rn",
        )

    def _sqlite_union_native_sum(self, item: SelectItem) -> bool:
        """SQLite UNION ALL aggregates: SUM/TOTAL/AVG are always recomputed over
        the union (idempotent, so the OLD and NEW steps of an UPDATE agree)."""
        return (
            self.dialect == Dialect.SQLITE
            and self._alg_mode == "union_all_agg"
            and item.is_aggregate
            and item.agg_func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG)
        )

    def _sqlite_acnt_map(self) -> Dict[str, str]:
        if not self._sqlite_exact_sum_enabled():
            return {}
        return getattr(self, "_sqlite_acnt_cols", {})

    def _sqlite_sumpn_map(self) -> Dict[str, Tuple[str, str]]:
        if not self._sqlite_exact_sum_enabled():
            return {}
        return getattr(self, "_sqlite_sumpn_cols", {})

    def _sqlite_scan_order_key_columns(self) -> List[str]:
        """Columns whose UPDATE reorders the table's native scan without
        touching a referenced column: the rowid (its alias, or the implicit
        ``rowid``), the primary key and every column of an index (a covering
        index scan visits rows in index order). SUM/TOTAL/AVG depend on the scan
        order (integer overflow, floating-point summation), so an UPDATE of
        these columns must reach the maintenance trigger, where the saturated
        bounds/dirty flags decide between the fold and a native recompute."""
        ts = self.primary_schema
        if self.dialect != Dialect.SQLITE or ts is None:
            return []
        if not any(
            it.is_aggregate and it.agg_func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG)
            for it in self._working_select_items
        ):
            return []
        cols = [c.name for c in ts.columns.values() if c.primary_key]
        cols += [col for ix in ts.indexes for entry in ix.columns for col in self._sqlite_index_entry_columns(entry, ts)]
        if not ts.without_rowid and not any(c.is_rowid_alias for c in ts.columns.values()):
            user_cols = {c.lower() for c in ts.columns}
            cols += [a for a in ("rowid", "_rowid_", "oid") if a not in user_cols][:1]
        return list(dict.fromkeys(cols))

    def _sqlite_scan_order_guard(self, mv_table: str, col_sum_map: Dict[str, str]) -> Optional[str]:
        """Boolean over the stored group of the UPDATEd row: its SUM/TOTAL/AVG
        may depend on the scan order (None: no such aggregate, no guard).

        An UPDATE that changes no column the view reads (see
        `_sqlite_scan_order_key_columns`) only matters then. It does not when
        both saturated partial sums of every SUM are below 2**63 - 1 and no
        SUM raises (no scan order can overflow), no value is approximate and
        every floating-point accumulator is below 2**52 (exact in any order).
        No guard (every such UPDATE reaches the trigger) when the guard cannot
        be decided from the stored group alone."""
        if not self._sqlite_scan_order_key_columns() or any(
            it.is_aggregate
            and it.agg_func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG)
            and not self._sqlite_folds_aggregate(it)
            for it in self._working_select_items
        ):
            return None  # TOTAL/AVG(DISTINCT) keep no bounds: every such UPDATE recomputes
        sat = self._SQLITE_SUM_PN_SAT
        limit = self._SQLITE_EXACT_FLOAT_LIMIT
        terms: List[str] = []
        for pos_col, neg_col in self._sqlite_sumpn_map().values():
            terms += [f"{mv_table}.{self._q(c)} >= {sat}" for c in (pos_col, neg_col)]
        terms += [f"{mv_table}.{self._q(f)} <> 0" for f in getattr(self, "_sqlite_sum_raise_cols", {}).values()]
        terms += [f"{mv_table}.{self._q(c)} <> 0" for c in self._sqlite_acnt_map().values()]
        accumulators = dict.fromkeys(
            [it.alias for it in self._working_select_items if it.is_aggregate and it.agg_func == AggFunc.TOTAL]
            + list(col_sum_map.values())
        )
        for col in accumulators:
            q_col = f"{mv_table}.{self._q(col)}"
            terms.append(f"(typeof({q_col}) = 'real' AND ({q_col} >= {limit} OR {q_col} <= -{limit}))")
        if not terms:
            return None
        grp_pred = self._group_match_predicate_tier1(mv_table, "NEW")
        return f"EXISTS (SELECT 1 FROM {mv_table} WHERE {grp_pred} AND ({' OR '.join(terms)}))"

    # Separate saturated partial sums of positive integers (P) and negative
    # integer magnitudes (M), both in [0, SAT] where SAT = 2**63 - 1.
    # Whenever P < SAT and M < SAT, every prefix sum of any scan order lies in
    # [-M, P] ⊆ [-(2**63 - 2), 2**63 - 2] ⊂ [-2**63, 2**63 - 1], so no scan
    # order can ever raise "integer overflow" and the O(1) algebraic fold is
    # guaranteed exact.
    _SQLITE_SUM_PN_SAT = "9223372036854775807"  # 2**63 - 1 (exact int64 max)
    _SQLITE_SUM_PN_HI_SAT = "2147483647"  # 2**31 - 1 (= SAT >> 32)

    @classmethod
    def _sqlite_pos_term_sql(cls, val_e: str) -> str:
        """Saturated positive integer part ``max(0, val_e)`` in ``[0, SAT]``."""
        return (
            f"(CASE WHEN typeof({val_e}) = 'integer' AND ({val_e}) > 0 "
            f"THEN ({val_e}) ELSE 0 END)"
        )

    @classmethod
    def _sqlite_neg_term_sql(cls, val_e: str) -> str:
        """Saturated negative integer magnitude ``min(SAT, max(0, -val_e))`` in ``[0, SAT]``.

        Guards ``val_e > -SAT`` before negating so ``-(-2**63)`` never runs.
        """
        sat = cls._SQLITE_SUM_PN_SAT
        return (
            f"(CASE WHEN typeof({val_e}) = 'integer' AND ({val_e}) < 0 THEN "
            f"(CASE WHEN ({val_e}) > -{sat} THEN -({val_e}) ELSE {sat} END) "
            f"ELSE 0 END)"
        )

    @classmethod
    def _sqlite_sum_part_terms(cls, eff: str, *, positive: bool) -> Tuple[str, str, str]:
        """Aggregates ``(large, hi, lo)`` of one partial sum: whether a value
        reaches ``SAT``, and the sums of the 32-bit halves of the others (which
        cannot overflow below 2**31 rows)."""
        sat = cls._SQLITE_SUM_PN_SAT
        e = f"({eff})"
        if positive:
            safe_v = f"(CASE WHEN typeof({e}) = 'integer' AND {e} > 0 AND {e} < {sat} THEN {e} ELSE 0 END)"
            large = f"COALESCE(MAX(CASE WHEN typeof({e}) = 'integer' AND {e} >= {sat} THEN 1 ELSE 0 END), 0)"
        else:
            safe_v = f"(CASE WHEN typeof({e}) = 'integer' AND {e} < 0 AND {e} > -{sat} THEN -{e} ELSE 0 END)"
            large = f"COALESCE(MAX(CASE WHEN typeof({e}) = 'integer' AND {e} <= -{sat} THEN 1 ELSE 0 END), 0)"
        return (
            large,
            f"COALESCE(SUM({safe_v} >> 32), 0)",
            f"COALESCE(SUM({safe_v} & 4294967295), 0)",
        )

    @classmethod
    def _sqlite_sum_part_value_sql(cls, large: str, hi: str, lo: str) -> str:
        """``MIN(SAT, sum)`` from the `_sqlite_sum_part_terms` values."""
        sat = cls._SQLITE_SUM_PN_SAT
        tot_hi = f"({hi} + ({lo} >> 32))"
        return (
            f"(CASE WHEN {large} = 1 OR {tot_hi} >= {cls._SQLITE_SUM_PN_HI_SAT} THEN {sat} "
            f"ELSE ({tot_hi} * 4294967296 + ({lo} & 4294967295)) END)"
        )

    @classmethod
    def _sqlite_sum_part_agg_sql(cls, eff: str, *, positive: bool) -> str:
        """Exact non-raising aggregate ``MIN(SAT, SUM(pos or neg_mag int values))``."""
        return cls._sqlite_sum_part_value_sql(*cls._sqlite_sum_part_terms(eff, positive=positive))

    @classmethod
    def _sqlite_sat_add_safe_cond(cls, a: str, b: str) -> str:
        """True iff ``a + b < SAT`` (with ``a, b in [0, SAT]``) without overflowing int64."""
        sat = cls._SQLITE_SUM_PN_SAT
        return f"({a} < {sat} AND {b} < {sat} AND {a} < {sat} - {b})"

    @classmethod
    def _sqlite_sat_add_sql(cls, a: str, b: str) -> str:
        sat = cls._SQLITE_SUM_PN_SAT
        return f"(CASE WHEN {cls._sqlite_sat_add_safe_cond(a, b)} THEN ({a} + {b}) ELSE {sat} END)"

    @classmethod
    def _sqlite_sat_inc_val_sql(cls, cur: str, val_e: str, *, positive: bool) -> str:
        """Compact single-row saturated increment of ``sumpos`` or ``sumneg``."""
        sat = cls._SQLITE_SUM_PN_SAT
        if positive:
            return (
                f"(CASE WHEN typeof({val_e}) = 'integer' AND ({val_e}) > 0 "
                f"THEN (CASE WHEN {cur} < {sat} - ({val_e}) THEN {cur} + ({val_e}) ELSE {sat} END) "
                f"ELSE {cur} END)"
            )
        return (
            f"(CASE WHEN typeof({val_e}) = 'integer' AND ({val_e}) < 0 "
            f"THEN (CASE WHEN ({val_e}) > -{sat} AND {cur} < {sat} + ({val_e}) "
            f"THEN {cur} - ({val_e}) ELSE {sat} END) "
            f"ELSE {cur} END)"
        )

    @classmethod
    def _sqlite_sat_dec_val_sql(cls, cur: str, val_e: str, *, positive: bool) -> str:
        """Compact single-row saturated decrement of ``sumpos`` or ``sumneg``."""
        sat = cls._SQLITE_SUM_PN_SAT
        if positive:
            return (
                f"(CASE WHEN typeof({val_e}) = 'integer' AND ({val_e}) > 0 "
                f"THEN (CASE WHEN {cur} < {sat} AND {cur} >= ({val_e}) THEN {cur} - ({val_e}) ELSE {sat} END) "
                f"ELSE {cur} END)"
            )
        return (
            f"(CASE WHEN typeof({val_e}) = 'integer' AND ({val_e}) < 0 "
            f"THEN (CASE WHEN {cur} < {sat} AND ({val_e}) > -{sat} AND {cur} >= -({val_e}) "
            f"THEN {cur} + ({val_e}) ELSE {sat} END) "
            f"ELSE {cur} END)"
        )

    @classmethod
    def _sqlite_sat_single_safe_cond(cls, q_sp: str, q_sn: str, val_e: str, *, is_plus: bool) -> str:
        """Compact flat fold-guard condition for one integer/NULL value ``val_e``."""
        sat = cls._SQLITE_SUM_PN_SAT
        if is_plus:
            return (
                f"{q_sp} < {sat} AND {q_sn} < {sat} "
                f"AND (({val_e}) <= 0 OR ({val_e}) IS NULL OR {q_sp} < {sat} - ({val_e})) "
                f"AND (({val_e}) >= 0 OR ({val_e}) IS NULL OR ({val_e}) > -{sat}) "
                f"AND (({val_e}) >= 0 OR ({val_e}) IS NULL OR {q_sn} < {sat} + ({val_e}))"
            )
        return (
            f"{q_sp} < {sat} AND {q_sn} < {sat} "
            f"AND (({val_e}) <= 0 OR ({val_e}) IS NULL OR {q_sp} >= ({val_e})) "
            f"AND (({val_e}) >= 0 OR ({val_e}) IS NULL OR ({val_e}) > -{sat}) "
            f"AND (({val_e}) >= 0 OR ({val_e}) IS NULL OR {q_sn} >= -({val_e}))"
        )

    @classmethod
    def _sqlite_sat_replace_parts(
        cls,
        cur: str,
        old_v: str,
        new_v: str,
        *,
        positive: bool,
        is_nn: bool,
    ) -> Tuple[str, str]:
        """Return ``(safe_cond, updated_expr)`` for updating one saturated partial
        sum (``sumpos`` or ``sumneg``) in a same-group UPDATE trigger.

        Short-circuits when neither ``old_v`` nor ``new_v`` has the matching sign
        so same-sign updates skip the opposite-sign partial-sum arithmetic.
        Assumes ``typeof(old_v) IN ('integer', 'null')`` and
        ``typeof(new_v) IN ('integer', 'null')`` when ``safe_cond`` is used in
        the fold guard; ``updated_expr`` guards ``typeof`` itself so a non-int
        value saturates cleanly.
        """
        sat = cls._SQLITE_SUM_PN_SAT
        if positive:
            active = f"(({old_v}) > 0 OR ({new_v}) > 0)"
            old_t = f"(CASE WHEN ({old_v}) > 0 THEN ({old_v}) ELSE 0 END)"
            new_t = f"(CASE WHEN ({new_v}) > 0 THEN ({new_v}) ELSE 0 END)"
            core = f"({cur} >= {old_t} AND ({cur} - {old_t}) < {sat} - {new_t})"
        else:
            active = f"(({old_v}) < 0 OR ({new_v}) < 0)"
            old_t = f"(CASE WHEN ({old_v}) < 0 THEN -({old_v}) ELSE 0 END)"
            new_t = f"(CASE WHEN ({new_v}) < 0 THEN -({new_v}) ELSE 0 END)"
            old_ok = f"({old_v}) > -{sat}" if is_nn else f"(({old_v}) IS NULL OR ({old_v}) > -{sat})"
            new_ok = f"({new_v}) > -{sat}" if is_nn else f"(({new_v}) IS NULL OR ({new_v}) > -{sat})"
            core = f"({old_ok} AND {new_ok} AND {cur} >= {old_t} AND ({cur} - {old_t}) < {sat} - {new_t})"
        safe = f"({cur} < {sat} AND (NOT {active} OR {core}))"
        if not is_nn:
            safe = f"({cur} < {sat} AND ({active} IS NOT 1 OR {core}))"
        upd = (
            f"(CASE WHEN {active} THEN ("
            f"CASE WHEN typeof({old_v}) IN ('integer', 'null') "
            f"AND typeof({new_v}) IN ('integer', 'null') AND {cur} < {sat} AND {core} "
            f"THEN ({cur} - {old_t}) + {new_t} ELSE {sat} END"
            f") ELSE {cur} END)"
        )
        return safe, upd

    def _sqlite_strict_integer_aggregate_arg(self, item: SelectItem) -> bool:
        """Whether a bare aggregate argument is guaranteed INTEGER by its STRICT source.

        SQLite STRICT tables reject every non-NULL value that cannot be losslessly
        converted to the declared INT/INTEGER type. That makes the approximate-value
        counter unnecessary for SUM/TOTAL/AVG over such a column. The separate
        dirty-row guard remains necessary for integer overflow and REAL precision.
        Do not extend this proof to expressions: even v + 1 can
        overflow into REAL, nor to non-STRICT sources that accept other storage
        classes, nor to generated columns, whose values STRICT does not check.
        """
        if (
            self.dialect != Dialect.SQLITE
            or self._alg_mode != "single"
            or not item.is_aggregate
            or item.agg_func not in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG)
            or not self._sqlite_folds_aggregate(item)
        ):
            return False
        schema = self.primary_schema
        if schema is None or not schema.strict or not item.arg_expr:
            return False
        col = self._lookup_col_def(item.arg_expr)
        # STRICT does not type-check generated columns: an INTEGER column
        # GENERATED AS (x * 0.1) stores REAL values.
        return (
            col is not None
            and not col.generated
            and col.data_type.strip().upper() in {"INT", "INTEGER"}
        )

    def _sqlite_dirty_needed(self) -> bool:
        """Whether exact-fold guards can mark backing rows for native recomputation."""
        return bool(self._sqlite_acnt_map() or getattr(self, "_sqlite_strict_int_aggregate_keys", ()))

    @staticmethod
    def _sqlite_is_approx_value_sql(val_e: str) -> str:
        return f"(CASE WHEN ({val_e}) IS NOT NULL AND typeof({val_e}) <> 'integer' THEN 1 ELSE 0 END)"

    # ------------------------------------------------------------------
    # SQLite SUM overflow: read-time error, never a write-time error
    # ------------------------------------------------------------------
    # Native SUM raises "integer overflow" when its integer running sum leaves
    # int64 in scan order: on SQLite >= 3.43 only if no non-INTEGER value is
    # seen at all (a REAL before the overflow keeps it in floating point, one
    # after it clears the error); on older versions whenever the overflow
    # happens before the first non-INTEGER value. The original view raises when
    # it is READ; writes to its base tables never fail. A stored SUM is
    # therefore computed without ever raising, and a group whose native SUM
    # raises stores the RAISE marker, which the reader view turns into the same
    # "integer overflow" error (the reader reads only the backing table).
    #
    # Two steps keep the common case one cheap pass over the group:
    # 1. `_sqlite_nonraising_sum_sql` (an aggregate) returns the native value
    #    when it is certain: (a) SQLite >= 3.43 with a REAL value present: native
    #    SUM is in floating-point mode and equals TOTAL bit for bit (same step
    #    function, same rows in the same order, same finalization); (b) no
    #    TEXT/BLOB values (their numeric type depends on their content) and
    #    absolute values adding up to less than 2**62, so no integer prefix can
    #    overflow in any order: TOTAL if a REAL is present, else the exact int64
    #    sum assembled from 32-bit halves. Otherwise it returns the UNRESOLVED
    #    marker.
    # 2. `_sqlite_sum_resolver_sql` (a correlated subquery over the same rows in
    #    the same scan order) replays the native step function exactly: TEXT and
    #    BLOB values are converted the way SUM converts them (a one-value native
    #    SUM), running sums of the 32-bit halves detect the first int64 overflow
    #    while the sum is still integer, and the result is the RAISE marker, TOTAL
    #    (floating-point mode) or the exact int64 sum.
    # The halves' sums cannot overflow below 2**31 non-NULL rows in one group.
    _SQLITE_SUM_RAISE = "X'00'"
    _SQLITE_SUM_UNRESOLVED = "X'01'"
    _SQLITE_SUM_CERTAIN_ABS_LIMIT = "4611686018427387904.0"  # 2**62

    def _sqlite_sum_real_never_raises(self) -> bool:
        """SQLite >= 3.43: a SUM that sees any REAL value never raises."""
        ev = self.engine_version
        return ev is not None and ev.at_least((3, 43))

    def _is_sqlite_resolved_sum(self, item: SelectItem) -> bool:
        """Stored SQLite SUM computed without raising at write time.

        Covers non-DISTINCT SUMs across single-table, join, and UNION ALL views,
        plus DISTINCT SUMs in single-table/DISTINCT Tier 1 views.
        """
        return (
            self.dialect == Dialect.SQLITE
            and item.agg_func == AggFunc.SUM
            and (not item.is_distinct or self._alg_mode in ("single", "distinct"))
        )

    def _sqlite_nonraising_distinct_sum_sql(self, eff: str) -> str:
        """Fast single-pass non-raising ``SUM(DISTINCT eff)`` for grouped population.

        When every non-NULL value is an INTEGER and both the positive and negative
        distinct partial sums are strictly below ``2**52`` (so ``TOTAL(DISTINCT eff)``
        is exact in binary64 with zero rounding and never raises ``integer overflow``),
        returns ``CAST(TOTAL(DISTINCT eff) AS INTEGER)`` (or ``NULL`` if all values
        are NULL). Otherwise returns ``_SQLITE_SUM_UNRESOLVED`` so the enclosing
        population query resolves only that group via ``_sqlite_distinct_sum_resolved_sql``.
        """
        e = f"({eff})"
        all_int_or_null = (
            f"COALESCE(MAX(CASE typeof({e}) WHEN 'integer' THEN 0 WHEN 'null' THEN NULL ELSE 1 END), 0) = 0"
        )
        pos_sum = f"TOTAL(DISTINCT CASE WHEN typeof({e}) = 'integer' AND {e} > 0 THEN 1.0 * {e} ELSE 0.0 END)"
        neg_sum = f"TOTAL(DISTINCT CASE WHEN typeof({e}) = 'integer' AND {e} < 0 THEN -1.0 * {e} ELSE 0.0 END)"
        return (
            f"(CASE WHEN {all_int_or_null} "
            f"AND {pos_sum} < {self._SQLITE_EXACT_FLOAT_LIMIT} "
            f"AND {neg_sum} < {self._SQLITE_EXACT_FLOAT_LIMIT} "
            f"THEN (CASE WHEN COUNT({e}) = 0 THEN NULL ELSE CAST(TOTAL(DISTINCT {e}) AS INTEGER) END) "
            f"ELSE {self._SQLITE_SUM_UNRESOLVED} END)"
        )

    def _sqlite_nonraising_sum_sql(self, eff: str, *, uncertain: Optional[str] = None) -> str:
        """SQLite aggregate equal to ``SUM(eff)`` whenever that value is certain,
        else ``uncertain`` (default: the UNRESOLVED marker); it never raises
        unless ``uncertain`` does."""
        e = f"({eff})"
        unresolved = uncertain if uncertain is not None else self._SQLITE_SUM_UNRESOLVED
        pos_sum = f"TOTAL(CASE WHEN {e} > 0 THEN 1.0 * {e} ELSE 0.0 END)"
        neg_sum = f"TOTAL(CASE WHEN {e} < 0 THEN -1.0 * {e} ELSE 0.0 END)"
        uncertain_bound = (
            f"({pos_sum} >= {self._SQLITE_SUM_CERTAIN_ABS_LIMIT} "
            f"OR {neg_sum} >= {self._SQLITE_SUM_CERTAIN_ABS_LIMIT})"
        )
        # kind: NULL = no non-NULL value, 0 = INTEGER only, else the
        # highest-ranked storage class present (REAL ranks first when it
        # alone decides the mode).
        real_first = self._sqlite_sum_real_never_raises()
        r_code, t_code = ("2", "1") if real_first else ("1", "2")
        kind = (
            f"MAX(CASE typeof({e}) WHEN 'integer' THEN 0 WHEN 'null' THEN NULL "
            f"WHEN 'real' THEN {r_code} ELSE {t_code} END)"
        )
        hi = f"SUM({e} >> 32)"
        lo = f"SUM({e} & 4294967295)"
        exact_int = f"(({hi} + ({lo} >> 32)) * 4294967296 + ({lo} & 4294967295))"
        if real_first:
            return (
                f"(CASE {kind} WHEN 2 THEN TOTAL({e}) WHEN 1 THEN {unresolved} "
                f"WHEN 0 THEN (CASE WHEN {uncertain_bound} "
                f"THEN {unresolved} ELSE {exact_int} END) END)"
            )
        return (
            f"(CASE {kind} WHEN 2 THEN {unresolved} "
            f"ELSE (CASE WHEN {uncertain_bound} THEN {unresolved} "
            f"WHEN {kind} = 1 THEN TOTAL({e}) ELSE {exact_int} END) END)"
        )

    def _sqlite_resolved_insert_select(
        self, q_target_cols: Sequence[str], select_exprs: Sequence[str]
    ) -> Optional[Tuple[str, str]]:
        """``SELECT`` of a grouped single-table population whose UNRESOLVED
        SQLite SUMs are resolved per group in the same statement (the resolver
        reads the group's rows, correlated to the grouped row), or None when the
        view stores no such SUM. Returned as the text before and after the
        grouped ``FROM`` clause."""
        resolved = {
            self._q(it.alias): it
            for it in self._working_select_items
            if it.is_aggregate and self._is_sqlite_resolved_sum(it) and not self._is_reader_derived_avg_item(it)
        }
        if not resolved:
            return None
        pfx = _fresh_internal_prefix(
            [self.raw_view.raw_select_sql],
            [col for ts in self._schemas_lower.values() for col in ts.columns],
            read=_sqlglot_dialect(self.dialect),
        )
        init = f"{pfx}init"
        res = f"{pfx}res"
        flag_of = {self._q(f): q_c for q_c, f in getattr(self, "_sqlite_sum_raise_cols", {}).items()}
        # Level 1 (``init``): the grouped values. Level 2 (``res``): each
        # resolved SUM once, as <pfx>r<i>. Level 3: the stored row; a raising
        # SUM stores TOTAL and sets its raise flag.
        r_alias = {q_c: f"{pfx}r{i}" for i, q_c in enumerate(resolved)}
        mid = [f"{init}.*"]
        for q_c, it in resolved.items():
            eff = self._effective_agg_value_expr(it, record_prefix=None)
            if it.is_distinct:
                resolver = self._sqlite_distinct_sum_resolved_sql(
                    it, init, processed_only=False, stored_keys=True
                )
            else:
                resolver = self._sqlite_sum_resolver_sql(
                    self._build_native_group_recompute(
                        self._sqlite_sum_resolver_input(eff), init, processed_only=False, stored_keys=True
                    )
                )
            mid.append(f"{self._sqlite_resolved_sum_sql(f'{init}.{q_c}', resolver)} AS {r_alias[q_c]}")
        outer: List[str] = []
        for q_c in q_target_cols:
            if q_c in resolved:
                r = f"{res}.{r_alias[q_c]}"
                if self._sqlite_sum_raise_col(resolved[q_c].alias):
                    eff = self._effective_agg_value_expr(resolved[q_c], record_prefix=None)
                    dist_kw = "DISTINCT " if resolved[q_c].is_distinct else ""
                    total = self._build_native_group_recompute(
                        f"TOTAL({dist_kw}{eff})", res, processed_only=False, stored_keys=True
                    )
                    outer.append(f"(CASE WHEN {r} IS {self._SQLITE_SUM_RAISE} THEN {total} ELSE {r} END)")
                else:
                    outer.append(r)
            elif q_c in flag_of and flag_of[q_c] in resolved:
                outer.append(f"({res}.{r_alias[flag_of[q_c]]} IS {self._SQLITE_SUM_RAISE})")
            elif q_c == self._q(self._SQLITE_DIRTY_COL):
                outer.append("0")
            else:
                outer.append(f"{res}.{q_c}")
        inner = ", ".join(f"{e} AS {c}" for e, c in zip(select_exprs, q_target_cols))
        # WHERE true: an upsert's SELECT must not end in a bare FROM clause.
        return (
            f"SELECT {', '.join(outer)} FROM (SELECT {', '.join(mid)} FROM (\nSELECT {inner}\n",
            f"\n) AS {init}) AS {res} WHERE true",
        )

    def _populate_agg_expr(self, item: SelectItem, qualify: Optional[Callable[[str], str]] = None) -> str:
        """Join/UNION ALL initial population: a SQLite SUM uses
        `_sqlite_nonraising_sum_sql` with ``uncertain=SUM(eff)`` so uncertain
        groups evaluate native ``SUM`` (which still raises on overflow).
        ``qualify`` maps a bare expression to the population query's references."""
        q = qualify if qualify is not None else (lambda e: e)
        if self._is_sqlite_resolved_sum(item):
            eff = q(self._effective_agg_value_expr(item, record_prefix=None))
            return self._sqlite_nonraising_sum_sql(eff, uncertain=f"SUM({eff})")
        return q(self._sql_backfill_agg_expr(item))

    def _sqlite_real_group_sum_sql(self, eff: str) -> Optional[str]:
        """Cheaper `_sqlite_nonraising_sum_sql` for a group known to hold a
        non-INTEGER value (positive approximate counter), or None when not
        applicable: SQLite >= 3.43 with a REAL present is TOTAL."""
        if not self._sqlite_sum_real_never_raises():
            return None
        e = f"({eff})"
        return f"(CASE WHEN MAX(typeof({e}) = 'real') THEN TOTAL({e}) ELSE {self._SQLITE_SUM_UNRESOLVED} END)"

    def _sqlite_sum_resolver_input(self, eff: str) -> str:
        """Select list of the resolver's row source: the SUM argument converted
        the way SUM converts it. A TEXT/BLOB value counts by its numeric type; a
        one-value native SUM performs exactly that conversion (INTEGER, or REAL
        as in the floating-point step) and cannot overflow."""
        e = f"({eff})"
        return (
            f"(CASE WHEN typeof({e}) IN ('text', 'blob') THEN (SELECT SUM(__mv_v) FROM (SELECT {e} AS __mv_v)) "
            f"ELSE {e} END) AS __mv_n"
        )

    def _sqlite_sum_resolver_sql(self, group_rows: str, *, order_by: Optional[str] = None) -> str:
        """Exact native SUM of one group, or the RAISE marker; never raises.

        ``group_rows`` is the parenthesized subquery
        ``(SELECT <_sqlite_sum_resolver_input(eff)> FROM <the group's rows>)``
        built exactly like the recompute it resolves, so the rows arrive in the
        same scan order (a window without ORDER BY consumes them in arrival
        order). ``order_by`` names a column of ``group_rows`` that records that
        order when the rows were reshuffled on the way."""
        rows = group_rows
        order = f"ORDER BY {order_by} " if order_by else ""
        w = f"OVER ({order}ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
        is_int = "typeof(__mv_n) = 'integer'"
        prefixes = (
            f"SELECT __mv_n, "
            f"SUM(CASE WHEN typeof(__mv_n) IN ('integer', 'null') THEN 0 ELSE 1 END) {w} AS __mv_nc, "
            f"SUM(CASE WHEN {is_int} THEN __mv_n >> 32 END) {w} AS __mv_ph, "
            f"SUM(CASE WHEN {is_int} THEN __mv_n & 4294967295 END) {w} AS __mv_pl "
            f"FROM {rows}"
        )
        # The first int64 overflow while the sum is still integer: the prefix
        # sum (ph * 2**32 + pl) leaves int64 iff its normalized high half does.
        high = "(__mv_ph + (__mv_pl >> 32))"
        overflowed = f"MAX(__mv_nc = 0 AND {is_int} AND ({high} > 2147483647 OR {high} < -2147483648))"
        raises = (
            f"({overflowed} AND MAX(__mv_nc) = 0)" if self._sqlite_sum_real_never_raises() else overflowed
        )
        hi = "SUM(CASE WHEN typeof(__mv_n) = 'integer' THEN __mv_n >> 32 END)"
        lo = "SUM(CASE WHEN typeof(__mv_n) = 'integer' THEN __mv_n & 4294967295 END)"
        exact_int = f"(({hi} + ({lo} >> 32)) * 4294967296 + ({lo} & 4294967295))"
        return (
            f"(SELECT CASE WHEN COUNT(__mv_n) = 0 THEN NULL "
            f"WHEN {raises} THEN {self._SQLITE_SUM_RAISE} "
            f"WHEN MAX(__mv_nc) > 0 OR {overflowed} THEN TOTAL(__mv_n) "
            f"ELSE {exact_int} END FROM ({prefixes}))"
        )

    def _sqlite_resolved_sum_sql(self, nonraising_sql: str, resolver_sql: str) -> str:
        """``nonraising_sql`` with an UNRESOLVED marker replaced by the resolver
        (evaluated only then; a NULL sum re-checks a group without values)."""
        return f"COALESCE(NULLIF({nonraising_sql}, {self._SQLITE_SUM_UNRESOLVED}), {resolver_sql})"

    def _sqlite_sum_raise_col(self, col: str) -> Optional[str]:
        """Raise-flag column of a stored SQLite SUM column (Tier 1 single-table
        views), or None (join/UNION ALL views store the RAISE marker instead)."""
        return getattr(self, "_sqlite_sum_raise_cols", {}).get(self._q(col))

    def _sqlite_sum_raise_guard(self, mv_table: str, col: str) -> str:
        """Fold guard term: a group whose native SUM raises is never folded (its
        stored value is TOTAL; only a recompute can clear the flag)."""
        flag = self._sqlite_sum_raise_col(col)
        return f" AND {mv_table}.{self._q(flag)} = 0" if flag else ""

    def _sqlite_sum_reader_map(self, mv_table: str) -> Dict[str, str]:
        """``{alias_lower: reader expression}`` for every stored SQLite SUM
        column. It raises "integer overflow" (abs() of the most negative int64;
        it depends on a column, so it is never constant-folded) where the
        raise flag is set (single-table views, which store TOTAL in the SUM
        column so an AVG can share it) or the RAISE marker is stored."""
        if self.dialect != Dialect.SQLITE:
            return {}
        out: Dict[str, str] = {}
        for item in self._working_select_items:
            if not (item.is_aggregate and self._is_sqlite_resolved_sum(item)) or item.alias.lower() in out:
                continue
            col = f"{mv_table}.{self._q(item.alias)}"
            flag = self._sqlite_sum_raise_col(item.alias)
            if flag:
                q_flag = f"{mv_table}.{self._q(flag)}"
                out[item.alias.lower()] = (
                    f"(CASE WHEN {q_flag} <> 0 THEN abs(-9223372036854775807 - 1 + 0 * {q_flag}) ELSE {col} END)"
                )
            else:
                out[item.alias.lower()] = (
                    f"(CASE WHEN typeof({col}) = 'blob' "
                    f"THEN abs(-9223372036854775807 - 1 + 0 * length({col})) ELSE {col} END)"
                )
        return out

    def _sqlite_sum_with_flag_sql(self, resolved_sql: str, total_sql: str) -> str:
        """Row value ``(stored SUM, raise flag)`` from a resolved SUM: the RAISE
        marker becomes TOTAL (the floating-point state of the raising native
        SUM, which an AVG sharing the column needs) and flag 1. The resolved
        expression is evaluated once; TOTAL only for a raising group."""
        return (
            f"(SELECT CASE WHEN __mv_r IS {self._SQLITE_SUM_RAISE} THEN {total_sql} ELSE __mv_r END, "
            f"__mv_r IS {self._SQLITE_SUM_RAISE} FROM (SELECT {resolved_sql} AS __mv_r))"
        )

    _HOLISTIC_AGG_FUNCS: frozenset[AggFunc] = frozenset(
        {
            AggFunc.GROUP_CONCAT,
            AggFunc.STRING_AGG,
            AggFunc.JSON_GROUP_ARRAY,
            AggFunc.JSON_GROUP_OBJECT,
            AggFunc.ARRAY_AGG,
        }
    )

    def _has_holistic_or_distinct_aggs(self) -> bool:
        return any(
            it.is_aggregate and (it.is_distinct or it.agg_func in self._HOLISTIC_AGG_FUNCS)
            for it in self._working_select_items
        )

    def _watermark_pk_column(self) -> Optional[str]:
        if not (self.watermark_catalog_table and self._alg_mode in ("single", "distinct")):
            return None
        if self._has_holistic_or_distinct_aggs():
            return None
        return self._resolve_pk_range_column(allow_sqlite_rowid=True)

    def _single_base_table_ref(self) -> Tuple[str, str]:
        """Return ``(from_clause, table_ref)`` for single-table Tier 1 queries.

        When the view aliases its sole base table (``FROM t AS a``), preserves
        the alias in ``from_clause`` (``t AS a``) and returns ``a`` as
        ``table_ref`` so unqualified and alias-qualified expressions both resolve.
        """
        q_base_t = self._q_source(self.view.base_table)
        base_alias = (
            self.view.joins[0].alias
            if len(self.view.joins) == 1
            and self.view.joins[0].alias
            and self.view.joins[0].alias.lower() != self.view.base_table.lower()
            else None
        )
        if base_alias:
            q_alias = self._q(base_alias)
            return (f"{q_base_t} AS {q_alias}", q_alias)
        return (q_base_t, q_base_t)

    def _build_native_group_recompute(
        self,
        agg_sql: str,
        record_prefix: str,
        *,
        processed_only: bool,
        rows_filter: Optional[str] = None,
        limit_one: bool = False,
        locking_read: bool = False,
        order_by: Optional[str] = None,
        stored_keys: bool = False,
    ) -> str:
        """Native aggregate over the record's group, optionally restricted to the
        rows the triggers have already folded (rows inside an active backfill
        watermark range are excluded, exactly like the trigger WHERE guards).
        ``record_prefix`` names the backing table, or (``stored_keys``) any
        relation exposing the backing table's group-key columns."""
        from_sql, q_ref = self._single_base_table_ref()
        conds: List[str] = []
        if self.view.where_clause:
            conds.append(f"({self._rewrite_expr_for_record(self.view.where_clause, q_ref)})")
        for g_expr in self._effective_group_by_exprs:
            if stored_keys or record_prefix == self._backing_table_name():
                rhs_g = f"{record_prefix}.{self._q(self._group_col_alias(g_expr))}"
            else:
                rhs_g = self._rewrite_expr_for_record(g_expr, record_prefix)
            lhs_g = self._rewrite_expr_for_record(g_expr, q_ref)
            if record_prefix == self._backing_table_name():
                lhs_g = self._pg_cast_if_array_expr(lhs_g, g_expr, stored_col=self._group_col_alias(g_expr))
            is_nn = self._is_simple_col_ref(g_expr) and self._col_def(g_expr).not_null
            if self.dialect == Dialect.POSTGRES and not is_nn:
                # IS NOT DISTINCT FROM alone would scan the whole source per group.
                conds.append(self._pg_nnd_key_eq(f"({lhs_g})", f"({rhs_g})"))
            else:
                conds.append(self._null_safe_eq(f"({lhs_g})", f"({rhs_g})", is_nullable=not is_nn))
        if rows_filter:
            conds.append(f"({rows_filter})")
        wm_pk = self._watermark_pk_column() if processed_only else None
        if wm_pk:
            q_pk = self._quote_pk_range_col(wm_pk)
            view_lit = self.db_view_name.replace("'", "''")
            conds.append(
                f"NOT EXISTS (SELECT 1 FROM {self.watermark_catalog_table} "
                f"WHERE view_name = '{view_lit}' AND backfill_active = 1 "
                f"AND (backfill_cursor_pk IS NULL OR ({q_ref}.{q_pk} > backfill_cursor_pk AND {q_ref}.{q_pk} <= backfill_max_pk)))"
            )
        where_part = f" WHERE {' AND '.join(conds)}" if conds else ""
        order_part = f" ORDER BY {order_by}" if order_by else ""
        limit_part = " LIMIT 1" if limit_one else ""
        lock_part = " LOCK IN SHARE MODE" if locking_read else ""
        return f"(SELECT {agg_sql} FROM {from_sql}{where_part}{order_part}{limit_part}{lock_part})"

    def _key_spelling_refresh_stmts(self, mv_table: str, record_prefix: str = "OLD") -> List[str]:
        """SQLite/MySQL/MariaDB: keep the displayed spelling of a collation-sensitive
        character group key one some member row currently has. Values equal under
        the key's collation (``'a'``/``'A'``, ``'a'``/``'a '``) share one group; SQL
        leaves open which spelling the group shows, but not that it shows one no
        row has. When the row that supplied the stored spelling leaves the group
        (DELETE, or an UPDATE that changes the value) and no remaining member
        spells it that way, take a survivor's spelling (all spelling-sensitive key
        columns together, from one row, so the shown values stay a row's own). A
        statement that finds a member with the stored spelling writes nothing."""
        if self.dialect not in (Dialect.SQLITE, Dialect.MYSQL) or not self._effective_group_by_exprs:
            return []
        alg_mode = getattr(self, "_alg_mode", "single")
        if alg_mode not in ("single", "distinct", "union_all_agg"):
            return []
        spelled_grp_aliases = self._spelled_group_aliases(self._effective_group_by_exprs)
        sensitive: List[SelectItem] = []
        seen_cols: Set[str] = set()
        for item in self._working_select_items:
            if item.is_aggregate or self._q(item.alias) in seen_cols:
                continue
            seen_cols.add(self._q(item.alias))
            if self._key_item_spelling_sensitive(item) or item.alias.lower() in spelled_grp_aliases:
                sensitive.append(item)
        if not sensitive:
            return []
        grp_pred = self._group_match_predicate_tier1(mv_table, record_prefix)
        # The member rows are read through the view's own FROM (alias kept, see
        # _single_base_table_ref), so their expressions are qualified the same way.
        _, q_ref = self._single_base_table_ref()
        sqlite = self.dialect == Dialect.SQLITE
        old_es = [self._rewrite_expr_for_record(it.raw_expr, record_prefix) for it in sensitive]
        q_cols = [self._q(it.alias) for it in sensitive]
        if alg_mode == "union_all_agg":
            # The members are the rows of the whole UNION ALL (every branch table).
            orig_item_map = getattr(self, "_uall_orig_item_map", {})
            sel_es = [orig_item_map.get(id(it), it).raw_expr for it in sensitive]
        else:
            sel_es = [self._rewrite_expr_for_record(it.raw_expr, q_ref) for it in sensitive]
        if sqlite:
            # Every spelling-sensitive column shows the leaving row's value (a NULL
            # shows NULL, which has no other spelling); at least one is text.
            # Wrap BOTH operands in COLLATE BINARY so an explicit COLLATE NOCASE/RTRIM
            # inside the left-hand expression cannot win over the right-hand BINARY.
            same_old = " AND ".join(
                f"(({mv_table}.{qc}) COLLATE BINARY) IS (({o}) COLLATE BINARY)" for qc, o in zip(q_cols, old_es)
            ) + " AND (" + " OR ".join(f"typeof({o}) = 'text'" for o in old_es) + ")"
            is_member = " AND ".join(
                f"(({e}) COLLATE BINARY) IS (({mv_table}.{qc}) COLLATE BINARY)" for qc, e in zip(q_cols, sel_es)
            )
            order = ", ".join(f"({e}) COLLATE BINARY" for e in sel_es) if len(sel_es) > 1 else None
        else:
            same_old = " AND ".join(
                f"CAST({mv_table}.{qc} AS BINARY) <=> CAST({o} AS BINARY)" for qc, o in zip(q_cols, old_es)
            ) + " AND (" + " OR ".join(f"{o} IS NOT NULL" for o in old_es) + ")"
            is_member = " AND ".join(
                f"CAST({e} AS BINARY) <=> CAST({mv_table}.{qc} AS BINARY)" for qc, e in zip(q_cols, sel_es)
            )
            order = ", ".join(f"CAST({e} AS BINARY)" for e in sel_es) if len(sel_es) > 1 else None
        lock = not sqlite and alg_mode in ("single", "distinct")

        def _members(agg: str, rows_filter: Optional[str], order_by: Optional[str]) -> str:
            if alg_mode == "union_all_agg":
                u_conds: List[str] = []
                if self.view.where_clause:
                    u_conds.append(f"({self.view.where_clause})")
                orig_grps = getattr(self, "_uall_orig_grp_exprs", self._effective_group_by_exprs)
                for orig_g, branch_g in zip(orig_grps, self._effective_group_by_exprs):
                    rhs_g = f"{mv_table}.{self._q(self._group_col_alias(branch_g))}"
                    u_conds.append(self._null_safe_eq(f"({orig_g})", f"({rhs_g})", is_nullable=True))
                if rows_filter:
                    u_conds.append(f"({rows_filter})")
                inner_u = getattr(self, "_union_all_inner_sql", "")
                if self.dialect == Dialect.MYSQL:
                    inner_u = self._mysql_apply_locking_read(inner_u)
                u_alias = self._q(getattr(self, "_union_all_sub_alias", "__mv_u"))
                w_u = f" WHERE {' AND '.join(u_conds)}" if u_conds else ""
                o_u = f" ORDER BY {order_by}" if order_by else ""
                return f"(SELECT {agg} FROM ({inner_u}) AS {u_alias}{w_u}{o_u} LIMIT 1)"
            return self._build_native_group_recompute(
                agg, mv_table, processed_only=True, rows_filter=rows_filter, limit_one=True,
                locking_read=lock, order_by=order_by,
            )

        assigns = [f"{qc} = COALESCE({_members(e, None, order)}, {mv_table}.{qc})" for qc, e in zip(q_cols, sel_es)]
        member = _members("1", is_member, None)
        return [
            f"UPDATE {mv_table}\n"
            f"    SET {', '.join(assigns)}\n"
            f"    WHERE ({grp_pred}) AND {same_old} AND {member} IS NULL;"
        ]

    def _sqlite_refresh_group_keys_stmts(
        self, mv_table: str, record_prefix: str = "OLD"
    ) -> List[str]:
        """Refresh projected SQLite group-key columns after DELETE/UPDATE.

        In SQLite, INTEGER 1 and REAL 1.0 (or 0 and -0.0, or -2^63 and -2^63.0)
        belong to the same GROUP BY / DISTINCT group. If the row whose storage
        class was stored as the backing row's representative leaves the group
        while other rows remain, refresh the stored column from a surviving row
        so the backing table never retains a storage class absent from the group.
        """
        if self.dialect != Dialect.SQLITE or not self._effective_group_by_exprs:
            return []
        mode = getattr(self, "_alg_mode", "single")
        grp_pred = self._group_match_predicate_tier1(mv_table, record_prefix)
        stmts: List[str] = []
        seen_cols: Set[str] = set()
        for item in self._working_select_items:
            if item.is_aggregate:
                continue
            q_col = self._q(item.alias)
            if q_col in seen_cols:
                continue
            seen_cols.add(q_col)
            old_val = self._rewrite_expr_for_record(item.raw_expr, record_prefix)
            if mode != "union_all_agg" and self._key_spelling_sensitive(self._key_class_for_key(item.raw_expr)):
                continue  # refreshed together with the other spelling-sensitive keys: _key_spelling_refresh_stmts
            if mode != "union_all_agg":
                c_def = self._lookup_col_def(item.raw_expr)
                if c_def is not None:
                    aff = _sqlite_type_affinity(c_def.data_type)
                    if aff in ("TEXT", "REAL"):
                        continue
                    if aff in ("INTEGER", "NUMERIC"):
                        guard = (
                            f"({old_val}) = -9223372036854775808 "
                            f"AND typeof({mv_table}.{q_col}) = typeof({old_val})"
                        )
                    else:
                        guard = (
                            f"typeof({old_val}) IN ('integer', 'real') "
                            f"AND typeof({mv_table}.{q_col}) = typeof({old_val})"
                        )
                else:
                    guard = (
                        f"typeof({old_val}) IN ('integer', 'real') "
                        f"AND typeof({mv_table}.{q_col}) = typeof({old_val})"
                    )
                _, q_ref = self._single_base_table_ref()
                sel_e = self._rewrite_expr_for_record(item.raw_expr, q_ref)
                subq = self._build_native_group_recompute(
                    sel_e, mv_table, processed_only=True, limit_one=True
                )
            else:
                guard = (
                    f"typeof({old_val}) IN ('integer', 'real') "
                    f"AND typeof({mv_table}.{q_col}) = typeof({old_val})"
                )
                inner_u = getattr(self, "_union_all_inner_sql", "")
                u_alias = self._q(getattr(self, "_union_all_sub_alias", "__mv_u"))
                orig_item = getattr(self, "_uall_orig_item_map", {}).get(id(item), item)
                orig_grps = getattr(self, "_uall_orig_grp_exprs", self._effective_group_by_exprs)
                u_conds: List[str] = []
                if self.view.where_clause:
                    u_conds.append(f"({self.view.where_clause})")
                for orig_g, branch_g in zip(orig_grps, self._effective_group_by_exprs):
                    rhs_g = f"{mv_table}.{self._q(self._group_col_alias(branch_g))}"
                    u_conds.append(self._null_safe_eq(f"({orig_g})", f"({rhs_g})", is_nullable=True))
                w_u = f" WHERE {' AND '.join(u_conds)}" if u_conds else ""
                subq = f"(SELECT {orig_item.raw_expr} FROM ({inner_u}) AS {u_alias}{w_u} LIMIT 1)"
            stmts.append(
                f"UPDATE {mv_table}\n"
                f"    SET {q_col} = COALESCE({subq}, {mv_table}.{q_col})\n"
                f"    WHERE ({grp_pred}) AND ({guard});"
            )
        return stmts

    # ------------------------------------------------------------------
    # PostgreSQL / MySQL / MariaDB: order-sensitive aggregates
    # ------------------------------------------------------------------
    # The native SUM/AVG of approximate (FLOAT/REAL/DOUBLE) values is a
    # floating-point accumulation in scan order, and VAR/STDDEV use the
    # engine's own streaming algorithm. An add/retract fold is not equivalent:
    # the folded value depends on values that were added and later removed
    # (1e16 + 1.5 - 1e16 folds to 2.0, the view returns 1.5). These columns are
    # never folded. After every fold statement of a trigger, backfill chunk or
    # transition-table body has locked the affected group rows, a SEPARATE
    # statement recomputes them with the view's own aggregate:
    #
    # * PostgreSQL READ COMMITTED takes a new snapshot per statement of a
    #   VOLATILE trigger function, so the recompute sees every writer that
    #   committed before this transaction obtained the group-row lock. (A
    #   recompute subquery inside the locking statement reads the snapshot
    #   taken before the lock wait and misses such writers.) REPEATABLE READ /
    #   SERIALIZABLE writers of the same group fail with a serialization error
    #   instead of waiting, so they never fold onto a stale row.
    # * MySQL/MariaDB InnoDB: the recompute is a locking read (LOCK IN SHARE
    #   MODE), which reads the latest committed row versions under every
    #   isolation level (a consistent read is stale under REPEATABLE READ and
    #   READ COMMITTED alike once the statement waited for the group row).
    #
    # Integer and fixed-point SUM, and AVG derivable from them, stay algebraic
    # and exact.
    _PGMY_STAT_FUNCS = (AggFunc.VAR_POP, AggFunc.VAR_SAMP, AggFunc.STDDEV_POP, AggFunc.STDDEV_SAMP)

    def _pgmy_native_recompute_item(self, item: SelectItem) -> bool:
        """True when a PostgreSQL/MySQL single-table aggregate column is
        maintained by a post-lock native recompute instead of a fold."""
        mode = getattr(self, "_alg_mode", "single")
        if self.dialect not in (Dialect.POSTGRES, Dialect.MYSQL) or not item.is_aggregate:
            return False
        # UNION ALL aggregates: PostgreSQL only. Order-sensitive ones are
        # rejected (see _order_sensitive_aggregate_limitations); the recompute
        # keeps exact ones race-free and is best effort under the opt-in.
        if mode == "union_all_agg" and self.dialect == Dialect.POSTGRES:
            # Statement-level maintenance decides once over the UNION ALL
            # column (orig_work_items), so a per-branch type cannot disagree.
            return self._is_order_sensitive_aggregate(item) or self._pg_union_sum_scale_may_vary(item)
        if mode != "single":
            return False
        if self._aggregates_a_quotient(item):
            return True
        return self._is_order_sensitive_aggregate(item, recomputed_anyway=True)

    # The aggregates that read the value of their argument and that a fold, an extreme or a distinct counter keeps
    # for a group: a COUNT of rows (or of non-NULL values) reads no digit of a quotient.
    _QUOTIENT_READING_AGGREGATES = (AggFunc.SUM, AggFunc.AVG, AggFunc.MIN, AggFunc.MAX)

    def _aggregates_a_quotient(self, item: SelectItem) -> bool:
        """MySQL/MariaDB: whether the aggregate reads a division (``/``) of its argument, which no fold,
        extreme or distinct counter reproduces: the engine keeps the digits of a quotient beyond its scale
        inside an expression and (depending on the engine and version) inside the aggregate, and rounds only
        when the value is stored or returned, so ``SUM(v / 3)`` of three rows of 1 is 1.0000 where three
        rounded additions give 0.9999. The group's aggregate is recomputed by the engine itself after the
        group row is locked (the strategy AVG over a non-exact argument already has)."""
        if self.dialect != Dialect.MYSQL or not item.arg_expr:
            return False
        reads = item.agg_func in self._QUOTIENT_READING_AGGREGATES or (
            item.agg_func == AggFunc.COUNT_COL and item.is_distinct
        )
        if not reads:
            return False
        return parse_sql_ast(item.arg_expr, dialect=self.dialect).find(sqlglot_exp.Div) is not None

    def _quotient_aggregate_items(self) -> List[SelectItem]:
        """The aggregates of the view that read a quotient (``_aggregates_a_quotient``), once per output column,
        whatever the shape of the view: the single-table recompute, the group-scoped recompute of a join and the
        full refresh all announce the same calls."""
        out: List[SelectItem] = []
        seen: Set[str] = set()
        for item in self._working_select_items:
            if item.alias in seen or not self._aggregates_a_quotient(item):
                continue
            seen.add(item.alias)
            out.append(item)
        return out

    def _is_order_sensitive_aggregate(self, item: SelectItem, *, recomputed_anyway: bool = False) -> bool:
        """Whether the engine's native result depends on the order in which
        the group's rows are accumulated (PostgreSQL/MySQL/MariaDB).

        Approximate (or not provably exact) SUM/AVG arguments accumulate in
        binary floating point; MySQL/MariaDB VAR/STDDEV accumulate in DOUBLE
        for every argument type; PostgreSQL VAR/STDDEV are exact NUMERIC for
        integer/numeric arguments. ``recomputed_anyway`` also selects the
        aggregates that are natively recomputed for other reasons (exact
        PostgreSQL VAR/STDDEV, AVG whose native scale a fold cannot
        reproduce), so that they share the race-free recompute statement.
        """
        if not item.is_aggregate:
            return False
        func = item.agg_func
        exact_arg = self._exact_numeric_precision_scale(item.arg_expr or "") is not None
        if func in self._PGMY_STAT_FUNCS:
            return recomputed_anyway or self.dialect == Dialect.MYSQL or not exact_arg
        if func == AggFunc.AVG and not item.is_distinct and recomputed_anyway and self._requires_native_avg_recompute(item):
            return True
        if (
            recomputed_anyway
            and func == AggFunc.SUM
            and exact_arg
            and self.dialect == Dialect.POSTGRES
            and not self._pg_numeric_scale_is_fixed(item.arg_expr or "")
        ):
            # PostgreSQL numeric addition keeps the larger display scale, so a
            # fold remembers the scale of removed rows (1.50 + 2 - 1.50 folds
            # to 2.00, the view returns 2). Only a fixed per-row scale folds.
            return True
        if func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG):
            # Only a provably exact (integer / fixed-point) argument may be
            # folded; anything else, including expressions of unknown type, is
            # treated as approximate.
            return not exact_arg
        return False

    def _pg_union_sum_scale_may_vary(self, item: SelectItem) -> bool:
        """A PostgreSQL SUM over a UNION ALL column that is not an integer
        column in every branch: numeric addition keeps the larger display
        scale, so a fold remembers the scale of removed rows (a NUMERIC(10,2)
        branch's 7.00 deleted from 7.00 + 15 leaves 15.00; the view returns
        15). Only all-integer branches fold."""
        if item.agg_func != AggFunc.SUM or not _is_simple_column_expr(item.arg_expr or "", dialect=self.dialect):
            return False
        parts = _split_top_level((item.arg_expr or "").strip(), ".", dialect=self.dialect)
        name = _unquote_ident(parts[-1], dialect=self.dialect).lower()
        branches = self._union_all_branch_specs
        aliases = [it.alias.lower() for it in branches[0].select_items]
        if name not in aliases:
            return True
        pos = aliases.index(name)
        for bs in branches:
            b_it = bs.select_items[pos]
            c_def = self._schemas_lower[bs.base_table.lower()].columns.get(b_it.source_col or "")
            tt = parse_type_text(c_def.data_type, self.dialect) if c_def is not None else None
            if tt is None or tt.params is not None or tt.array_dims or tt.head_words not in _PG_INTEGER_TYPES:
                return True
        return False

    def _pg_numeric_scale_is_fixed(self, expr: str) -> bool:
        """Whether every row of a PostgreSQL exact-numeric expression has the
        same display scale: integer columns, NUMERIC(p, s) columns with an
        explicit scale, numeric literals, combined only by +, - and *.
        (Unconstrained NUMERIC columns, division, CASE/COALESCE and functions
        can produce a data-dependent scale.)"""
        try:
            root = parse_sql_ast(expr, dialect=self.dialect)
        except (SqlglotError, AttributeError, TypeError, ValueError):
            return False

        def fixed(node: Any) -> bool:
            if isinstance(node, sqlglot_exp.Column):
                c_def = self._lookup_col_def(node.sql(dialect=_sqlglot_dialect(self.dialect)))
                if c_def is None:
                    return False
                tt = parse_type_text(c_def.data_type, Dialect.POSTGRES)
                if tt is None or not tt.plain_head or tt.array_dims or tt.collation is not None or tt.modifiers:
                    return False
                if tt.params is None and tt.head_words in _PG_INTEGER_TYPES:
                    return True
                return (
                    tt.head_words in (("NUMERIC",), ("DECIMAL",))
                    and tt.params is not None
                    and len(tt.params) == 2
                    and tt.params_are_ints
                )
            if isinstance(node, sqlglot_exp.Literal):
                return not node.args.get("is_string")
            if isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Neg)):
                return fixed(node.this)
            if isinstance(node, (sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul)):
                return fixed(node.this) and fixed(node.expression)
            return False

        return fixed(root)

    def _pgmy_scan_ordered_agg_sql(self, item: SelectItem, *, native_sum: bool = False) -> str:
        """The view's aggregate, accumulated in the order the original view
        reads the group's rows.

        PostgreSQL: a sequential scan (the plan of a full ``GROUP BY`` over a
        table: Seq Scan + HashAggregate / plain Aggregate) returns rows in
        ``ctid`` order, while a group-filtered recompute may use an index or
        bitmap scan, which returns HOT-updated rows in root line-pointer order
        and can therefore accumulate in a different order (measured: 1-ulp
        VAR_SAMP difference). ``AGG(x ORDER BY ctid)`` pins the accumulation
        order to the sequential-scan order whatever access path is chosen.
        DISTINCT aggregates accumulate their sorted distinct values and need
        no pinning. MySQL/MariaDB InnoDB returns a group's rows in clustered
        primary-key order through the table scan and through any secondary
        index on the group key (whose entries are ordered by (key, pk)).
        """
        agg_sql = self._sql_backfill_agg_expr(item, native_sum=native_sum)
        if self.dialect != Dialect.POSTGRES or item.is_distinct or not self._is_order_sensitive_aggregate(item):
            # Exact NUMERIC accumulation does not depend on the order.
            return agg_sql
        func = item.agg_func
        if func is None or func not in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG, *self._PGMY_STAT_FUNCS):
            return agg_sql
        eff = self._effective_agg_value_expr(item, record_prefix=None)
        # Qualified like the recompute that embeds it (its FROM keeps the view's alias).
        order = f" ORDER BY {self._single_base_table_ref()[1]}.ctid"
        if func == AggFunc.TOTAL:
            return f"COALESCE(1.0 * SUM({eff}{order}), 0.0)"
        return f"{func.value}({eff}{order})"

    def _pgmy_native_recompute_items(self) -> List[SelectItem]:
        seen: Set[str] = set()
        out: List[SelectItem] = []
        for item in self._working_select_items:
            if not self._pgmy_native_recompute_item(item):
                continue
            q_col = self._q(item.alias)
            if q_col in seen:
                continue
            seen.add(q_col)
            out.append(item)
        return out

    def _pgmy_native_recompute_stmt(
        self, mv_table: str, where_sql: str, *, record_prefix: Optional[str] = None
    ) -> Optional[str]:
        """The recompute of a trigger program, which binds no parameters."""
        stmt = self._pgmy_native_recompute(mv_table, where_sql, record_prefix=record_prefix)
        return None if stmt is None else stmt.substitute()

    def _pgmy_native_recompute(
        self,
        mv_table: str,
        where_sql: str,
        *,
        processed_only: bool = True,
        rows_filter: Optional[str] = None,
        from_params: Optional[BoundSQL] = None,
        record_prefix: Optional[str] = None,
    ) -> Optional[BoundSQL]:
        """``UPDATE`` recomputing every order-sensitive column of the backing
        rows selected by ``where_sql`` from the base table natively.

        Callers must only select group rows that an earlier statement of the
        same transaction has already locked (see the class comment above).
        ``from_params`` adds a one-row derived table (PostgreSQL ``FROM``,
        MySQL multi-table ``JOIN``) that ``rows_filter``/``where_sql`` may use.
        """
        items = self._pgmy_native_recompute_items()
        if not items:
            return None
        locking = self.dialect == Dialect.MYSQL
        if (
            self.dialect == Dialect.MYSQL
            and record_prefix is not None
            and getattr(self, "_alg_mode", "single") == "single"
        ):
            # One locking scan of the record's group computing every column
            # (a derived table cannot correlate to the backing row on MySQL
            # 8.0 < 8.0.14 / MariaDB, so the group is matched against the
            # trigger record). Besides reading the group once instead of once
            # per column, this keeps the stored trigger programs small: MySQL
            # 8.4 caches a parse tree per trigger and opened table instance
            # (`memory/sql/sp_head::main_mem_root` reached 2.6 GiB in the
            # native differential suite with one scalar subquery per column).
            agg_list = ", ".join(
                f"{self._pgmy_scan_ordered_agg_sql(item)} AS {self._q(item.alias)}" for item in items
            )
            scan = self._build_native_group_recompute(
                agg_list, record_prefix, processed_only=processed_only,
                rows_filter=rows_filter, locking_read=True,
            )
            sets = ", ".join(
                f"{mv_table}.{self._q(item.alias)} = __mv_r.{self._q(item.alias)}" for item in items
            )
            return bound_sql(
                f"UPDATE {mv_table} INNER JOIN {scan} AS __mv_r ON TRUE\n"
                f"    SET {sets}\n"
                f"    WHERE {where_sql};"
            )
        assignments: List[str] = []
        for item in items:
            target = (
                f"{mv_table}.{self._q(item.alias)}"
                if (self.dialect == Dialect.MYSQL and from_params)
                else self._q(item.alias)
            )
            if getattr(self, "_alg_mode", "single") == "union_all_agg":
                # PostgreSQL only: the view's own aggregate over the UNION ALL,
                # correlated to the backing row's group columns.
                recompute = self._build_recompute_subquery_raw(item, mv_table)
            else:
                recompute = self._build_native_group_recompute(
                    self._pgmy_scan_ordered_agg_sql(item),
                    mv_table,
                    processed_only=processed_only,
                    rows_filter=rows_filter,
                    locking_read=locking,
                )
            assignments.append(f"{target} = {recompute}")
        sep = ",\n        "
        if from_params and self.dialect == Dialect.MYSQL:
            return bound_sql(
                f"UPDATE {mv_table} INNER JOIN ", from_params, " ON TRUE\n"
                f"    SET {sep.join(assignments)}\n"
                f"    WHERE {where_sql};"
            )
        from_part = bound_sql("\n    FROM ", from_params) if from_params else ""
        return bound_sql(
            f"UPDATE {mv_table}\n"
            f"    SET {sep.join(assignments)}", from_part, f"\n    WHERE {where_sql};"
        )

    def _mysql_group_prelock(self, mv_table: str, row_count_col: str) -> Optional[Dict[str, str]]:
        """MySQL/MariaDB: statements for BEFORE triggers that lock the affected
        existing backing rows before the base row is written.

        The post-lock recompute is a locking read of the group's base rows.
        If a writer wrote its base row first and then waited for the group
        row, the group-row holder's locking read would wait for that base row
        and InnoDB would report a deadlock. Locking the group row first makes
        every writer of an existing group queue on the group row before it
        writes base rows of that group (measured, MySQL 9.7, 4 writers / 6
        indexed groups, 600 single-write transactions: 15-26 -> 0-3
        deadlocks). A group that does not exist yet is not pre-created: a
        placeholder row created by BEFORE INSERT can be orphaned when the
        INSERT turns into an UPDATE of another group (INSERT ... ON DUPLICATE
        KEY UPDATE, found by the native differential fuzzer); concurrent
        creators of one new group can still deadlock (reported, retryable),
        as can UPDATE/DELETE, which lock their base row before any trigger
        runs.
        """
        if self.dialect != Dialect.MYSQL or not self._pgmy_native_recompute_items():
            return None
        grp_exprs = self._effective_group_by_exprs
        q_rc = self._q(row_count_col)

        def lock(record: str) -> str:
            return (
                f"UPDATE {mv_table} SET {q_rc} = {mv_table}.{q_rc}\n"
                f"        WHERE {self._group_match_predicate_tier1(mv_table, record)};"
            )

        if grp_exprs:
            new_key = self._canonical_group_pk_expr(
                [self._rewrite_expr_for_record(g, "NEW") for g in grp_exprs], key_types=self._group_key_output_types()
            )
            old_key = self._canonical_group_pk_expr(
                [self._rewrite_expr_for_record(g, "OLD") for g in grp_exprs], key_types=self._group_key_output_types()
            )
            new_first = f"({new_key}) < ({old_key})"
        else:
            new_first = "FALSE"
        return {"lock_new": lock("NEW"), "lock_old": lock("OLD"), "new_first": new_first}

    def _pgmy_chunk_recompute_stmt(self, mv_table: str, pk_col: str, *, script: bool) -> Optional[BoundSQL]:
        """Backfill-chunk follow-up: recompute the groups the chunk merged,
        over the rows folded once the chunk is merged (rows up to the chunk's
        upper bound, plus rows above the claimed range, which the triggers
        maintain).

        A driver binds the bounds into a one-row table. The standalone script
        reads its variables directly: MariaDB rejects references to such a
        table from the EXISTS subquery of a multi-table UPDATE inside a stored
        procedure (1054 Unknown column '__mv_p.lo')."""
        if not self._pgmy_native_recompute_items():
            return None
        _, q_base_t = self._single_base_table_ref()
        q_pk = self._q(pk_col)
        params: Optional[BoundSQL] = None
        if script:
            lo, hi = SCRIPT_CHUNK_BOUNDS[self.dialect]
        else:
            lo, hi = "__mv_p.lo", "__mv_p.hi"
            int_type = "BIGINT" if self.dialect == Dialect.POSTGRES else "SIGNED"
            params = bound_sql(
                "(SELECT CAST(", CHUNK_LOWER, f" AS {int_type}) AS lo, CAST(", CHUNK_UPPER, f" AS {int_type}) AS hi) AS __mv_p"
            )
        folded = f"{q_base_t}.{q_pk} <= {hi}"
        if self.watermark_catalog_table:
            view_lit = self.db_view_name.replace("'", "''")
            folded += (
                f" OR NOT EXISTS (SELECT 1 FROM {self.watermark_catalog_table} "
                f"WHERE view_name = '{view_lit}' AND backfill_active = 1 "
                f"AND {q_base_t}.{q_pk} <= backfill_max_pk)"
            )
        touched = self._build_native_group_recompute(
            "1", mv_table, processed_only=False,
            rows_filter=f"{q_base_t}.{q_pk} > {lo} AND {q_base_t}.{q_pk} <= {hi}",
        )
        return self._pgmy_native_recompute(
            mv_table,
            f"EXISTS {touched}",
            processed_only=False,
            rows_filter=folded,
            from_params=params,
        )

    def _sqlite_guarded_fold(
        self,
        mv_table: str,
        acc_col: str,
        acnt_col: Optional[str],
        fold_expr: str,
        own_val: str,
        exact_conds: List[str],
        *,
        sumpn_cols: Optional[Tuple[str, str]] = None,
        is_plus: bool = True,
    ) -> str:
        """Fold only when the fold is provably equal to the native aggregate.

        Otherwise keep the stored value and record the condition; the caller
        marks the row dirty and a final statement recomputes the group natively
        after every fold step of the trigger has run. Deciding per step would be
        wrong for UPDATE: a recompute in the OLD step already includes the NEW
        row, so folding NEW onto it would count NEW twice.
        """
        q_acc = self._q(acc_col)
        counter_guard = f"{mv_table}.{self._q(acnt_col)} = 0 AND " if acnt_col else ""
        sumpn_guard = ""
        if sumpn_cols and self._sqlite_sum_raise_col(acc_col) is not None:
            pos_col, neg_col = sumpn_cols
            q_sp = f"{mv_table}.{self._q(pos_col)}"
            q_sn = f"{mv_table}.{self._q(neg_col)}"
            pn_cond = self._sqlite_sat_single_safe_cond(q_sp, q_sn, own_val, is_plus=is_plus)
            sumpn_guard = f" AND {pn_cond}"
        cond = (
            f"({counter_guard}"
            f"typeof({own_val}) IN ('integer', 'null') "
            # Integer accumulator (visible SUM, stored without affinity): the
            # fold is exact unless int64 arithmetic overflowed or either the
            # positive partial sum or negative partial magnitude can reach
            # 2**63 - 1 (where a different scan order could overflow an
            # intermediate prefix sum even if the fold does not).
            f"AND ((typeof({mv_table}.{q_acc}) IN ('integer', 'null') "
            f"AND typeof({fold_expr}) IN ('integer', 'null'){sumpn_guard}) OR "
            # REAL-affinity accumulators (TOTAL, hidden AVG sums): integer
            # arithmetic in binary64 is exact only below 2**52.
            f"(typeof({mv_table}.{q_acc}) = 'real' AND "
            f"ABS({mv_table}.{q_acc}) + ABS(1.0 * COALESCE({own_val}, 0)) "
            f"< {self._SQLITE_EXACT_FLOAT_LIMIT})){self._sqlite_sum_raise_guard(mv_table, acc_col)})"
        )
        exact_conds.append(cond)
        return f"(CASE WHEN {cond} THEN {fold_expr} ELSE {mv_table}.{q_acc} END)"

    def _sqlite_dirty_fold_assignment(self, mv_table: str, exact_conds: Sequence[str]) -> str:
        q_dirty = self._q(self._SQLITE_DIRTY_COL)
        if not exact_conds:
            return f"{q_dirty} = {mv_table}.{q_dirty}"
        uniq = list(dict.fromkeys(exact_conds))
        return f"{q_dirty} = CASE WHEN {' AND '.join(uniq)} THEN {mv_table}.{q_dirty} ELSE 1 END"

    def _is_reader_derived_avg_item(self, item: SelectItem) -> bool:
        """True when an AVG column is computed in the reader view from maintained
        SUM/COUNT columns instead of being stored and updated on every row."""
        return (
            item.is_aggregate
            and item.agg_func == AggFunc.AVG
            and item.alias.lower() in getattr(self, "_reader_derived_avg_aliases", ())
        )

    def _replace_reader_col_refs(
        self, expr: str, replacements: Dict[str, str], *, preserve_alias: bool = False, strict: bool = False
    ) -> str:
        """Replace unqualified column references in a reader-view AST expression.

        Operates on the parsed SQLGlot AST (`exp.Column` with no table qualifier)
        so SQL type keywords (e.g. `CAST(... AS REAL)`), `NULL` literals, and
        escaped double-quoted aliases are never corrupted. ``strict``: a parse
        failure raises instead of leaving the expression unchanged (required
        when an unreplaced reference would read a sentinel value).
        """
        if not expr or not replacements:
            return expr
        sg_d = _sqlglot_dialect(self.dialect)
        parsed_reps: Dict[str, sqlglot_exp.Expr] = {}
        try:
            for k, v in replacements.items():
                parsed_reps[k] = parse_sql_ast(v, dialect=self.dialect)
            root = parse_sql_ast(expr, dialect=self.dialect)
        except Exception:
            if strict:
                raise
            return expr

        def _xform(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            if isinstance(node, sqlglot_exp.Column) and not node.table:
                low = (node.name or "").lower()
                if low in parsed_reps:
                    return parsed_reps[low].copy()
            return node

        if preserve_alias and isinstance(root, sqlglot_exp.Alias):
            new_this = root.this.transform(_xform)
            new_root = sqlglot_exp.Alias(this=new_this, alias=root.args.get("alias"))
            return new_root.sql(dialect=sg_d)
        return root.transform(_xform).sql(dialect=sg_d)

    def _sqlite_recompute_dirty_stmt(
        self,
        mv_table: str,
        record_prefix: Optional[str],
        col_sum_map: Dict[str, str],
        expr_key_fn: Callable[[SelectItem], str],
        *,
        rows_filter: Optional[str] = None,
    ) -> Optional[str]:
        """Recompute SUM/TOTAL/AVG of dirty groups natively, then clear the flag.

        Trigger form (``record_prefix`` OLD/NEW): the record's group, over the
        rows the triggers have folded (active backfill range excluded).
        Backfill-chunk form (``record_prefix`` None): every dirty group, over
        the rows selected by ``rows_filter`` (the rows folded once the chunk
        is merged)."""
        processed_only = record_prefix is not None
        acnt_map = self._sqlite_acnt_map()
        dirty_keys = set(acnt_map) | set(getattr(self, "_sqlite_strict_int_aggregate_keys", ()))
        if not dirty_keys:
            return None
        assignments: List[str] = []
        seen: Set[str] = set()
        for item in self._working_select_items:
            if not item.is_aggregate or not self._sqlite_folds_aggregate(item):
                continue
            if self._is_reader_derived_avg_item(item):
                continue
            ekey = expr_key_fn(item)
            if ekey not in dirty_keys or item.agg_func not in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG):
                continue
            q_col = self._q(item.alias)
            if q_col in seen:
                continue
            seen.add(q_col)

            def _group(agg_sql: str) -> str:
                return self._build_native_group_recompute(
                    agg_sql, mv_table, processed_only=processed_only, rows_filter=rows_filter
                )

            if item.is_distinct:
                # No chunked backfill reads a DISTINCT view: its groups are
                # populated whole, and the recompute is the trigger form.
                assert processed_only and rows_filter is None, "SUM(DISTINCT) has no chunked backfill"
                flag = self._sqlite_sum_raise_col(item.alias)
                assert flag is not None
                eff = self._effective_agg_value_expr(item, record_prefix=None)
                resolved = self._sqlite_distinct_sum_resolved_sql(item, mv_table, processed_only=True)
                assignments.append(
                    f"({q_col}, {self._q(flag)}) = "
                    + self._sqlite_sum_with_flag_sql(resolved, _group(f"TOTAL(DISTINCT {eff})"))
                )
                continue
            if not self._is_sqlite_resolved_sum(item):
                assignments.append(f"{q_col} = {_group(self._sql_backfill_agg_expr(item))}")
                continue
            eff = self._effective_agg_value_expr(item, record_prefix=None)
            value = _group(self._sqlite_nonraising_sum_sql(eff))
            real_sql = self._sqlite_real_group_sum_sql(eff)
            if real_sql is not None and ekey in acnt_map:
                # A group holding a non-INTEGER value (the common recompute)
                # needs only the floating-point branch: two aggregates, one pass.
                # (STRICT INTEGER arguments have no counter and no such value.)
                q_acnt = self._q(acnt_map[ekey])
                value = f"(CASE WHEN {mv_table}.{q_acnt} > 0 THEN {_group(real_sql)} ELSE {value} END)"
            resolved = self._sqlite_resolved_sum_sql(
                value, self._sqlite_sum_resolver_sql(_group(self._sqlite_sum_resolver_input(eff)))
            )
            flag = self._sqlite_sum_raise_col(item.alias)
            if flag:
                assignments.append(
                    f"({q_col}, {self._q(flag)}) = "
                    + self._sqlite_sum_with_flag_sql(resolved, _group(f"TOTAL({eff})"))
                )
            else:
                assignments.append(f"{q_col} = {resolved}")
        ekey_to_item ={expr_key_fn(it): it for it in self._working_select_items if it.is_aggregate}
        for ekey, sum_col in col_sum_map.items():
            q_col = self._q(sum_col)
            if ekey not in dirty_keys or q_col in seen:
                continue
            seen.add(q_col)
            eff = self._effective_agg_value_expr(ekey_to_item[ekey], record_prefix=None)
            # Hidden AVG sums have REAL affinity. TOTAL equals SUM converted to
            # REAL but never raises "integer overflow" (native AVG does not).
            assignments.append(
                f"{q_col} = "
                + self._build_native_group_recompute(
                    f"TOTAL({eff})", mv_table, processed_only=processed_only, rows_filter=rows_filter
                )
            )
        for ekey, (sumpos_col, sumneg_col) in self._sqlite_sumpn_map().items():
            eff = self._effective_agg_value_expr(ekey_to_item[ekey], record_prefix=None)
            q_pos, q_neg = self._q(sumpos_col), self._q(sumneg_col)
            if q_pos in seen:
                continue
            seen.update((q_pos, q_neg))
            # One pass over the group sets both partial sums (over its distinct
            # values for a DISTINCT SUM, which the fold also tracks per value).
            distinct = ekey_to_item[ekey].is_distinct
            part_arg = "__mv_dv" if distinct else eff
            parts = {
                f"__mv_{name}_{kind}": term
                for name, positive in (("p", True), ("n", False))
                for kind, term in zip(("large", "hi", "lo"), self._sqlite_sum_part_terms(part_arg, positive=positive))
            }
            rows = self._build_native_group_recompute(
                f"DISTINCT ({eff}) AS __mv_dv" if distinct else ", ".join(f"{term} AS {alias}" for alias, term in parts.items()),
                mv_table,
                processed_only=processed_only,
                rows_filter=rows_filter,
            )
            if distinct:
                rows = f"(SELECT {', '.join(f'{term} AS {alias}' for alias, term in parts.items())} FROM {rows})"
            values = ", ".join(
                self._sqlite_sum_part_value_sql(f"__mv_{n}_large", f"__mv_{n}_hi", f"__mv_{n}_lo") for n in ("p", "n")
            )
            assignments.append(f"({q_pos}, {q_neg}) = (SELECT {values} FROM {rows})")
        q_dirty = self._q(self._SQLITE_DIRTY_COL)
        assignments.append(f"{q_dirty} = 0")
        where = f"{mv_table}.{q_dirty} = 1"
        if record_prefix is not None:
            where = f"({self._group_match_predicate_tier1(mv_table, record_prefix)}) AND {where}"
        return (
            f"UPDATE {mv_table}\n"
            f"    SET {', '.join(assignments)}\n"
            f"    WHERE {where};"
        )

    def _sqlite_chunk_rows_filter(self, pk_col: str, folded_upper: str) -> str:
        """Rows folded once the current pk-range chunk is merged.

        ``folded_upper`` is the SQL for the highest pk folded so far (the
        chunk's bound upper placeholder, or the script's maximum). Rows above
        the claimed backfill range are folded
        by the triggers (see the trigger watermark guard). Qualified like the
        group recompute that embeds it (its FROM keeps the view's alias)."""
        q_base_t = self._single_base_table_ref()[1]
        q_pk = self._quote_pk_range_col(pk_col)
        cond = f"{q_base_t}.{q_pk} <= {folded_upper}"
        if self.watermark_catalog_table:
            view_lit = self.db_view_name.replace("'", "''")
            cond += (
                f" OR NOT EXISTS (SELECT 1 FROM {self.watermark_catalog_table} "
                f"WHERE view_name = '{view_lit}' AND backfill_active = 1 "
                f"AND (backfill_cursor_pk IS NULL OR {q_base_t}.{q_pk} <= backfill_max_pk))"
            )
        return cond

    def _compile_tier1_algebraic(self) -> MaterializedViewPlan:
        view_name = self.view.view_name
        mv_table = self._backing_table_name()
        work_items = self._working_select_items
        grp_exprs = self._effective_group_by_exprs
        has_nullable_grp = self._has_nullable_group_col()
        use_pg_nnd = self._pg_use_native_nnd_key()

        count_star_alias: Optional[str] = None
        for item in work_items:
            if (
                item.is_aggregate
                and item.agg_func == AggFunc.COUNT_STAR
                and not item.filter_where
            ):
                count_star_alias = item.alias
                break
        row_count_col = self._q(count_star_alias) if count_star_alias else "__mv_row_count"

        col_defs_sql: List[str] = []
        user_columns: List[str] = [it.alias for it in self.view.select_items]
        pk_type = self._canonical_group_pk_type()

        if not grp_exprs:
            col_defs_sql.append("__mv_global_id INTEGER NOT NULL PRIMARY KEY")
        elif has_nullable_grp and not use_pg_nnd:
            col_defs_sql.append(f"__mv_pk {pk_type} NOT NULL PRIMARY KEY")

        non_agg_aliases_lower = {
            item.alias.lower() for item in work_items if not item.is_aggregate
        }
        seen_hidden_grp: Set[str] = set()
        for g_expr in grp_exprs:
            mv_col = self._group_col_alias(g_expr)
            if mv_col.lower() not in non_agg_aliases_lower and mv_col.lower() not in seen_hidden_grp:
                seen_hidden_grp.add(mv_col.lower())
                if self.dialect == Dialect.SQLITE:
                    dt = "BLOB" + self._sqlite_key_collate_suffix(g_expr)
                else:
                    c_def = self._lookup_col_def(g_expr)
                    if c_def:
                        dt = self._normalize_dialect_type(c_def.data_type)
                    else:
                        fake_it = SelectItem(raw_expr=g_expr, alias=mv_col, is_aggregate=False)
                        dt = self._infer_expr_storage_type(fake_it)
                    if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT":
                        dt = "VARCHAR(255)"
                if self.dialect == Dialect.MYSQL:
                    dt = dt + self._key_col_collate_suffix(g_expr, dt)
                nn = " NOT NULL" if not has_nullable_grp else ""
                col_defs_sql.append(f"{self._q(mv_col)} {dt}{nn}")

        def _expr_key(item: SelectItem) -> str:
            eff = self._effective_agg_value_expr(item, record_prefix=None).strip().lower()
            return f"{'dist:' if item.is_distinct else ''}{eff}"

        col_nonnull_count_map: Dict[str, str] = {}
        col_sum_map: Dict[str, str] = {}
        col_sum2_map: Dict[str, str] = {}
        col_true_cnt_map: Dict[str, str] = {}
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]] = {}

        for item in work_items:
            if not item.is_aggregate:
                continue
            ekey = _expr_key(item)
            if item.agg_func == AggFunc.COUNT_COL:
                col_nonnull_count_map[ekey] = self._q(item.alias)
            elif item.agg_func == AggFunc.SUM:
                has_var_for_ekey = any(
                    w.is_aggregate
                    and _expr_key(w) == ekey
                    and w.agg_func in (AggFunc.VAR_POP, AggFunc.VAR_SAMP, AggFunc.STDDEV_POP, AggFunc.STDDEV_SAMP)
                    for w in work_items
                )
                # A stored SQLite SUM holds TOTAL where the native SUM raises (its
                # raise flag is set), so an AVG of the same argument can share it.
                if not has_var_for_ekey:
                    col_sum_map[ekey] = self._q(item.alias)
            if item.is_distinct and ekey not in distinct_aux_tables:
                p = self.object_prefix if self.object_prefix else "__matview_"
                aux_tbl = self._bounded_ident(f"{p}dist_", f"{self.logical_view_name}__{_sanitize_ident(item.alias)}")
                if self.dialect == Dialect.SQLITE:
                    # BLOB (no affinity) preserves SQLite's exact storage classes
                    # in __val so e.g. TEXT '-0' and INTEGER 0 remain distinct.
                    val_dt = "BLOB" + self._sqlite_key_collate_suffix(item.arg_expr or "")
                else:
                    c_arg = self._lookup_col_def(item.arg_expr)
                    if c_arg:
                        val_dt = self._normalize_dialect_type(c_arg.data_type)
                    else:
                        fake_val = SelectItem(
                            raw_expr=item.arg_expr or "",
                            alias="__val",
                            is_aggregate=False,
                        )
                        val_dt = self._infer_expr_storage_type(fake_val)
                    if self.dialect == Dialect.MYSQL and val_dt.upper() == "TEXT":
                        val_dt = "VARCHAR(255)"
                    if self.dialect == Dialect.MYSQL:
                        # DISTINCT compares under the argument's collation: so must the store
                        val_dt = val_dt + self._key_col_collate_suffix(item.arg_expr or "", val_dt)
                distinct_aux_tables[ekey] = (aux_tbl, item, val_dt)

        group_mv_cols: List[str] = []
        for g in grp_exprs:
            mc = self._group_col_alias(g)
            if mc not in group_mv_cols:
                group_mv_cols.append(mc)
        indexed_cols_lower = self._indexed_column_names_lower(group_mv_cols)

        backing_col_map = _build_backing_col_map(
            self._compound_reader_exprs, work_items, self.dialect
        )
        backing_col_map_lower = {k.lower(): v for k, v in backing_col_map.items()}

        def _extract_ast_col_names_lower(sql_frag: str, *, is_index_col: bool = False) -> Set[str]:
            found: Set[str] = set()
            if not sql_frag or not sql_frag.strip():
                return found
            try:
                ast_node = (
                    _parse_index_col_ast(sql_frag, self.dialect)
                    if is_index_col
                    else parse_sql_ast(sql_frag, dialect=self.dialect)
                )
                for col_node in ast_node.find_all(sqlglot_exp.Column):
                    if col_node.name:
                        found.add(col_node.name.lower())
            except Exception:
                try:
                    for tk in _tokenize_sql(sql_frag, read=_sqlglot_dialect(self.dialect)):
                        if _is_word_or_ident_token(tk):
                            found.add(_strip_outer_ident_quotes(tk.text).lower())
                except Exception:
                    pass
            return found

        user_idx_cols_lower: Set[str] = set()
        for idx_spec in self.user_indexes:
            idx_frags: List[Tuple[str, bool]] = [(c, True) for c in idx_spec.columns]
            if idx_spec.where_clause:
                idx_frags.append((idx_spec.where_clause, False))
            for frag, is_col_spec in idx_frags:
                raw_unq = _strip_outer_ident_quotes(frag.strip()).lower()
                refs = _extract_ast_col_names_lower(frag, is_index_col=is_col_spec)
                refs.add(raw_unq)
                for ref in list(refs):
                    user_idx_cols_lower.add(ref)
                    mapped = backing_col_map_lower.get(ref)
                    if mapped:
                        user_idx_cols_lower.update(_extract_ast_col_names_lower(mapped))

        self._reader_derived_avg_aliases: Set[str] = set()
        if self.dialect in (Dialect.SQLITE, Dialect.MYSQL) and self._alg_mode == "single":
            for item in work_items:
                if (
                    item.is_aggregate
                    and item.agg_func == AggFunc.AVG
                    and not item.is_distinct
                    and not self._pgmy_native_recompute_item(item)
                    and not self._requires_native_avg_recompute(item)
                    and item.alias.lower() not in user_idx_cols_lower
                ):
                    self._reader_derived_avg_aliases.add(item.alias.lower())

        for item in work_items:
            if not item.is_aggregate:
                if self.dialect == Dialect.SQLITE:
                    dt = "BLOB" + self._sqlite_key_collate_suffix(item.raw_expr)
                else:
                    c_def = self._lookup_col_def(item.raw_expr)
                    bound_t = self._bound_output_type(item.alias)
                    dt = bound_t or (
                        self._normalize_dialect_type(c_def.data_type)
                        if c_def
                        else self._infer_expr_storage_type(item)
                    )
                    if self.dialect == Dialect.MYSQL and not bound_t and dt.upper() == "TEXT" and item.alias.lower() in indexed_cols_lower:
                        dt = "VARCHAR(255)"
                if self.dialect == Dialect.MYSQL:
                    dt = dt + self._key_col_collate_suffix(item.raw_expr, dt)
                nn = " NOT NULL" if (grp_exprs and not has_nullable_grp) else ""
                col_defs_sql.append(f"{self._q(item.alias)} {dt}{nn}")
            elif self._is_reader_derived_avg_item(item):
                # Computed in the reader view from the maintained SUM/COUNT
                # columns instead of stored and updated on every row.
                continue
            else:
                storage_type = self._infer_expr_storage_type(item)
                if self.dialect == Dialect.MYSQL and not self._bound_output_type(item.alias) and storage_type.upper() == "TEXT" and item.alias.lower() in indexed_cols_lower:
                    storage_type = "VARCHAR(255)"
                if item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL):
                    col_defs_sql.append(f"{self._q(item.alias)} {storage_type} NOT NULL DEFAULT 0")
                    # A COUNT output only ever holds an integer: provable for STRICT backing tables.
                    self._sqlite_provable_int_cols = frozenset(self._sqlite_provable_int_cols | {item.alias})
                elif item.agg_func == AggFunc.TOTAL:
                    # SQLite TOTAL returns NULL when the floating-point sum is
                    # NaN (e.g. inf + -inf); NOT NULL would reject the write.
                    total_nn = "" if self.dialect == Dialect.SQLITE else " NOT NULL"
                    col_defs_sql.append(f"{self._q(item.alias)} {storage_type}{total_nn} DEFAULT 0.0")
                else:
                    col_defs_sql.append(f"{self._q(item.alias)} {storage_type}")

        if count_star_alias is None:
            col_defs_sql.append(f"{row_count_col} {self._int_type()} NOT NULL DEFAULT 0")

        counted_funcs = (
            AggFunc.SUM,
            AggFunc.AVG,
            AggFunc.VAR_POP,
            AggFunc.VAR_SAMP,
            AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP,
            AggFunc.BIT_XOR,
            AggFunc.BOOL_AND,
            AggFunc.BOOL_OR,
        )
        aux_idx = 0
        for item in work_items:
            if not item.is_aggregate or item.agg_func is None:
                continue
            ekey = _expr_key(item)
            safe_id = _sanitize_ident(item.alias)
            if item.agg_func in counted_funcs or (item.agg_func == AggFunc.COUNT_STAR and item.filter_where):
                if item.agg_func == AggFunc.COUNT_STAR and item.filter_where:
                    col_nonnull_count_map[ekey] = self._q(item.alias)
                elif not item.is_distinct and self._pgmy_native_recompute_item(item):
                    # Natively recomputed from the group's rows after the lock
                    # (PostgreSQL/MySQL/MariaDB): no running non-NULL count is
                    # read. A folded aggregate over the same expression still
                    # allocates the shared counter when the loop reaches it.
                    pass
                elif ekey not in col_nonnull_count_map:
                    # For an unfiltered, non-distinct NOT NULL base column on a
                    # single-table view, COUNT(col) == COUNT(*): reuse the
                    # backing row-count column instead of maintaining a duplicate.
                    if (
                        self._alg_mode == "single"
                        and not item.filter_where
                        and not item.is_distinct
                        and item.arg_expr
                        and self._is_simple_col_ref(item.arg_expr)
                        and self._col_def(item.arg_expr).not_null
                    ):
                        col_nonnull_count_map[ekey] = row_count_col
                    else:
                        aux_idx += 1
                        cnt_col = self._bound_helper_col("__mv_cnt_", safe_id, f"_{aux_idx}")
                        col_nonnull_count_map[ekey] = cnt_col
                        col_defs_sql.append(f"{cnt_col} {self._int_type()} NOT NULL DEFAULT 0")

            # Natively recomputed (PostgreSQL/MySQL order-sensitive) AVG and
            # VAR/STDDEV need no running sums; folding them would only risk
            # overflow/underflow errors in columns nothing reads.
            hidden_sums_needed = not self._pgmy_native_recompute_item(item)
            if hidden_sums_needed and item.agg_func in (
                AggFunc.AVG,
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                if ekey not in col_sum_map:
                    aux_idx += 1
                    sum_col = self._bound_helper_col("__mv_sum_", safe_id, f"_{aux_idx}")
                    col_sum_map[ekey] = sum_col
                    col_defs_sql.append(f"{sum_col} {self._var_accum_type(item)}")

            if hidden_sums_needed and item.agg_func in (
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                if ekey not in col_sum2_map:
                    aux_idx += 1
                    s2_prefix = "__mv_m2_" if self.dialect == Dialect.SQLITE else "__mv_sum2_"
                    sum2_col = self._bound_helper_col(s2_prefix, safe_id, f"_{aux_idx}")
                    col_sum2_map[ekey] = sum2_col
                    col_defs_sql.append(f"{sum2_col} {self._var_accum_type(item, squared=True)}")

            if item.agg_func in (AggFunc.BOOL_AND, AggFunc.BOOL_OR):
                if ekey not in col_true_cnt_map:
                    aux_idx += 1
                    tcnt_col = self._bound_helper_col("__mv_tcnt_", safe_id, f"_{aux_idx}")
                    col_true_cnt_map[ekey] = tcnt_col
                    col_defs_sql.append(f"{tcnt_col} {self._int_type()} NOT NULL DEFAULT 0")

        self._sqlite_acnt_cols = {}
        self._sqlite_sumpn_cols: Dict[str, Tuple[str, str]] = {}
        self._sqlite_strict_int_aggregate_keys: Set[str] = set()
        self._sqlite_sum_raise_cols: Dict[str, str] = {}
        if self._sqlite_exact_sum_enabled():
            for item in work_items:
                if (
                    item.is_aggregate
                    and item.agg_func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG)
                    and self._sqlite_folds_aggregate(item)
                ):
                    ekey = _expr_key(item)
                    if item.agg_func == AggFunc.SUM and ekey not in self._sqlite_sumpn_cols:
                        aux_idx += 1
                        sumpos_col = f"__mv_sumpos_{_sanitize_ident(item.alias)}_{aux_idx}"
                        aux_idx += 1
                        sumneg_col = f"__mv_sumneg_{_sanitize_ident(item.alias)}_{aux_idx}"
                        self._sqlite_sumpn_cols[ekey] = (sumpos_col, sumneg_col)
                        # Always exact integers in [0, 2**63 - 1]: provably INTEGER for STRICT backing tables.
                        self._sqlite_provable_int_cols = frozenset(
                            self._sqlite_provable_int_cols | {sumpos_col, sumneg_col}
                        )
                        col_defs_sql.append(f"{sumpos_col} {self._int_type()} NOT NULL DEFAULT 0")
                        col_defs_sql.append(f"{sumneg_col} {self._int_type()} NOT NULL DEFAULT 0")
                    if self._sqlite_strict_integer_aggregate_arg(item):
                        self._sqlite_strict_int_aggregate_keys.add(ekey)
                        continue
                    if ekey not in self._sqlite_acnt_cols:
                        aux_idx += 1
                        acnt_col = f"__mv_acnt_{_sanitize_ident(item.alias)}_{aux_idx}"
                        self._sqlite_acnt_cols[ekey] = acnt_col
                        col_defs_sql.append(f"{acnt_col} {self._int_type()} NOT NULL DEFAULT 0")
            if self._sqlite_dirty_needed():
                # STRICT integer arguments need no approximate-value counter,
                # but still need the exact-fold guard for overflow / REAL precision.
                col_defs_sql.append(f"{self._SQLITE_DIRTY_COL} {self._int_type()} NOT NULL DEFAULT 0")
            for item in work_items:
                if item.is_aggregate and self._is_sqlite_resolved_sum(item) and self._sqlite_sum_raise_col(item.alias) is None:
                    aux_idx += 1
                    raise_col = f"__mv_sumraise_{_sanitize_ident(item.alias)}_{aux_idx}"
                    self._sqlite_sum_raise_cols[self._q(item.alias)] = raise_col
                    # Only ever 0 or 1: provably INTEGER for STRICT backing tables.
                    self._sqlite_provable_int_cols = frozenset(self._sqlite_provable_int_cols | {raise_col})
                    col_defs_sql.append(f"{raise_col} {self._int_type()} NOT NULL DEFAULT 0")

        pk_cols = self._tier1_pk_cols()
        if grp_exprs and not has_nullable_grp:
            col_defs_sql.append(f"PRIMARY KEY ({', '.join(self._q(c) for c in pk_cols)})")
        elif use_pg_nnd:
            col_defs_sql.append(f"UNIQUE NULLS NOT DISTINCT ({', '.join(self._q(c) for c in pk_cols)})")

        backing_table_ddl = self._create_table_ddl(
            mv_table,
            col_defs_sql,
            is_backing_store=True,
        )

        aux_ddls: List[str] = []
        aux_names: List[str] = []
        aux_index_specs: List[Tuple[str, str, List[str], bool]] = []
        for ekey, (aux_tbl, rep_item, val_dt) in distinct_aux_tables.items():
            aux_names.append(aux_tbl)
            aux_col_defs: List[str] = []
            if not grp_exprs:
                aux_col_defs.append("__mv_global_id INTEGER NOT NULL")
                aux_pk = ["__mv_global_id", "__val"]
            elif has_nullable_grp and not use_pg_nnd:
                aux_col_defs.append(f"__mv_pk {pk_type} NOT NULL")
                aux_pk = ["__mv_pk", "__val"]
            else:
                aux_pk = []
                for g_expr in grp_exprs:
                    mc = self._group_col_alias(g_expr)
                    if self.dialect == Dialect.SQLITE:
                        dt = "BLOB" + self._sqlite_key_collate_suffix(g_expr)
                    else:
                        c_def = self._lookup_col_def(g_expr)
                        if c_def:
                            dt = self._normalize_dialect_type(c_def.data_type)
                        else:
                            fake_grp = SelectItem(raw_expr=g_expr, alias=mc, is_aggregate=False)
                            dt = self._infer_expr_storage_type(fake_grp)
                        if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT":
                            dt = "VARCHAR(255)"
                        if self.dialect == Dialect.MYSQL:
                            dt = dt + self._key_col_collate_suffix(g_expr, dt)
                    nn_aux = "" if use_pg_nnd else " NOT NULL"
                    aux_col_defs.append(f"{self._q(mc)} {dt}{nn_aux}")
                    aux_pk.append(self._q(mc))
                aux_pk.append(self._q("__val"))
            aux_col_defs.append(f"{self._q('__val')} {val_dt} NOT NULL")
            aux_col_defs.append(f"{self._q('__ref_cnt')} {self._int_type()} NOT NULL DEFAULT 0")
            if use_pg_nnd:
                aux_col_defs.append(f"UNIQUE NULLS NOT DISTINCT ({', '.join(aux_pk)})")
            else:
                aux_col_defs.append(f"PRIMARY KEY ({', '.join(aux_pk)})")
            aux_ddls.append(
                self._create_table_ddl(
                    aux_tbl, aux_col_defs, is_backing_store=False, pk_cols=None if use_pg_nnd else aux_pk,
                    is_auxiliary_store=True,
                )
            )
            aux_index_specs.append((aux_tbl, rep_item.alias, list(aux_pk), bool(grp_exprs and (not has_nullable_grp or use_pg_nnd))))

        can_pg15_unique_nnd = (
            bool(grp_exprs)
            and has_nullable_grp
            and not use_pg_nnd
            and self._alg_mode in ("single", "distinct")
            and len(set(c.lower() for c in group_mv_cols)) == len(grp_exprs)
            and all(
                (cd := self._lookup_col_def(g)) is not None
                and any(tk in cd.data_type.upper() for tk in ("INT", "CHAR", "TEXT"))
                for g in grp_exprs
            )
        )
        index_ddls, index_names = self._build_all_index_ddls(
            mv_table=mv_table,
            auto_group_cols=group_mv_cols,
            has_pk_on_group_cols=(bool(grp_exprs) and (not has_nullable_grp or use_pg_nnd)),
            backing_col_map=backing_col_map,
            unique_group_nulls_not_distinct=can_pg15_unique_nnd,
        )
        for aux_tbl, rep_alias, aux_pk_cols, has_nonnull_grp in aux_index_specs:
            a_ddls, a_names = self._build_aux_dist_index_ddls(
                aux_tbl=aux_tbl,
                item_alias=rep_alias,
                aux_pk_cols=aux_pk_cols,
                has_group_cols=has_nonnull_grp,
            )
            index_ddls.extend(a_ddls)
            index_names.extend(a_names)
        if self._sqlite_dirty_needed():
            # Backfill chunks recompute every dirty group; a partial index keeps
            # that lookup proportional to the dirty groups, not the store size.
            dirty_idx = self._bounded_ident(
                f"{self.object_prefix or '__matview_'}idx_", self.logical_view_name, "__dirty"
            )
            index_ddls.append(
                f"CREATE INDEX {self._q(dirty_idx)} ON {mv_table} ({self._SQLITE_DIRTY_COL}) "
                f"WHERE {self._SQLITE_DIRTY_COL} = 1;"
            )
            index_names.append(dirty_idx)

        derived_avg_reader_map: Dict[str, str] = {}
        for item in work_items:
            if not self._is_reader_derived_avg_item(item):
                continue
            ekey = _expr_key(item)
            q_cnt = self._q(col_nonnull_count_map[ekey])
            q_sum = self._q(col_sum_map[ekey])
            if self.dialect == Dialect.MYSQL:
                # Use NULLIF(cnt, 0) instead of CASE WHEN ... END so MySQL 9.x
                # does not prematurely round the DECIMAL division to 4 digits
                # before enclosing arithmetic (e.g. AVG(v) * 2), matching native
                # Item_sum_avg intermediate decimal precision across MySQL 8.4/9.7
                # and MariaDB.
                derived_avg_reader_map[item.alias.lower()] = self._avg_from_sum_count_sql(
                    item, q_sum, f"NULLIF({q_cnt}, 0)"
                )
            else:
                derived = self._avg_from_sum_count_sql(item, q_sum, q_cnt)
                derived_avg_reader_map[item.alias.lower()] = (
                    f"(CASE WHEN {q_cnt} = 0 THEN NULL ELSE {derived} END)"
                )
            # The division's own precision can exceed the engine's AVG type.
            derived_avg_reader_map[item.alias.lower()] = self._read_as_bound_type(
                item.alias, derived_avg_reader_map[item.alias.lower()]
            )

        # SQLite SUM columns hold the RAISE marker where the original view
        # raises "integer overflow" (see _sqlite_nonraising_sum_sql).
        sum_reader_map = self._sqlite_sum_reader_map(mv_table)
        strict_reader_refs = bool(sum_reader_map)
        derived_avg_reader_map.update(sum_reader_map)
        reader_select_override: List[str] = []
        for u_col in user_columns:
            comp_expr = self._compound_reader_exprs.get(u_col)
            if comp_expr is not None and comp_expr.strip().lower() != u_col.strip().lower():
                expr_s = (
                    self._replace_reader_col_refs(
                        comp_expr, derived_avg_reader_map, preserve_alias=True, strict=strict_reader_refs
                    )
                    if derived_avg_reader_map
                    else comp_expr
                )
                reader_select_override.append(expr_s)
            elif u_col.lower() in derived_avg_reader_map:
                reader_select_override.append(
                    f"{derived_avg_reader_map[u_col.lower()]} AS {self._q(u_col)}"
                )
            else:
                reader_select_override.append(u_col)
        reader_having_filter = (
            self._replace_reader_col_refs(
                self._rewritten_having_clause, derived_avg_reader_map, strict=strict_reader_refs
            )
            if self._rewritten_having_clause and derived_avg_reader_map
            else self._rewritten_having_clause
        )
        reader_view_ddl, ro_trigs, ro_trig_names, ro_fn_names = (
            self._build_readonly_view_and_triggers(
                view_name,
                mv_table,
                user_columns,
                select_exprs_override=reader_select_override,
                extra_where_filter=reader_having_filter,
            )
        )

        initial_populate_sqls, inc_spec = self._build_initial_populate_and_inc_spec_tier1(
            mv_table=mv_table,
            count_star_alias=count_star_alias,
            row_count_col=row_count_col,
            col_nonnull_count_map=col_nonnull_count_map,
            col_sum_map=col_sum_map,
            col_sum2_map=col_sum2_map,
            col_true_cnt_map=col_true_cnt_map,
            distinct_aux_tables=distinct_aux_tables,
            expr_key_fn=_expr_key,
        )

        pg_reconcile_ddl: Optional[str] = None
        pg_reconcile_fn: Optional[str] = None
        pg_bracket: Optional[PgStatementBracket] = None
        if self.dialect == Dialect.POSTGRES:
            wm_pk_col = self._watermark_pk_column()
            stg_cols = self._pg_stage_cols_for_table(
                self.view.base_table,
                extra_cols=[wm_pk_col] if wm_pk_col else (),
            )
            stg_tbl, stg_ddl, stg_idx, stg_idx_ddl = self._pg_join_stage_table_ddls(
                self.view.base_table, stg_cols
            )
            aux_ddls.append(stg_ddl)
            aux_names.append(stg_tbl)
            index_ddls.append(stg_idx_ddl)
            index_names.append(stg_idx)

            pg_spec, pg_source = self._pg_single_table_aggregate_spec_and_source(
                mv_table=mv_table,
                row_count_col=row_count_col,
                col_nonnull_count_map=col_nonnull_count_map,
                col_sum_map=col_sum_map,
                col_sum2_map=col_sum2_map,
                col_true_cnt_map=col_true_cnt_map,
                distinct_aux_tables=distinct_aux_tables,
                expr_key_fn=_expr_key,
            )
            pg_reconcile_fn = self._pg_reconcile_fn_name()
            staged_sel = self._pg_staged_rows_select(stg_tbl)
            reconcile_source = PgDeltaSource(
                from_sql=lambda _signed, s=staged_sel: f"(\n        {s}\n        ) AS __mv_d",
                sign=pg_source.sign,
                where=pg_source.where,
                keys=pg_source.keys,
                values=pg_source.values,
                extras=pg_source.extras,
            )
            reconcile_body = self._pg_aggregate_body(
                pg_spec, [reconcile_source], "UPDATE", force_recompute_extremes=True
            )
            pg_reconcile_ddl = self._pg_reconcile_fn_ddl(
                pg_reconcile_fn, mv_table, [stg_tbl], reconcile_body
            )
            pg_bracket = PgStatementBracket(
                lock_table=mv_table,
                source_bit=1,
                reconcile_fn=pg_reconcile_fn,
                stage_sqls=self._pg_stage_sqls_for_table(self.view.base_table, stg_tbl, stg_cols),
                trunc_cleanup_sql=(
                    f"DELETE FROM {stg_tbl} "
                    f"WHERE __mv_tx = pg_catalog.txid_current() AND __mv_seq = __mv_blk.__mv_bseq;"
                ),
            )

        trigger_ddls, trig_names, fn_names = self._build_tier1_triggers(
            view_name=view_name,
            mv_table=mv_table,
            base_t=self.view.base_table,
            row_count_col=row_count_col,
            col_nonnull_count_map=col_nonnull_count_map,
            col_sum_map=col_sum_map,
            col_sum2_map=col_sum2_map,
            col_true_cnt_map=col_true_cnt_map,
            distinct_aux_tables=distinct_aux_tables,
            expr_key_fn=_expr_key,
            initial_populate_sqls=initial_populate_sqls,
            pg_bracket=pg_bracket,
        )
        if pg_reconcile_ddl and pg_reconcile_fn:
            trigger_ddls = [pg_reconcile_ddl, *trigger_ddls]
            fn_names = [pg_reconcile_fn, *fn_names]

        return MaterializedViewPlan(
            dialect=self.dialect,
            strategy=self.strategy,
            view_spec=self.view,
            backing_table_name=mv_table,
            backing_table_ddl=backing_table_ddl,
            auxiliary_table_ddls=aux_ddls,
            index_ddls=index_ddls,
            initial_populate_sqls=initial_populate_sqls,
            trigger_ddls=trigger_ddls,
            readonly_trigger_ddls=ro_trigs,
            user_columns=user_columns,
            reader_view_ddl=reader_view_ddl,
            incremental_backfill_spec=inc_spec,
            auxiliary_table_names=aux_names,
            trigger_names=ro_trig_names + trig_names,
            function_names=ro_fn_names + fn_names,
            limitations=self.limitations,
            object_prefix=self.object_prefix,
            db_view_name=self.db_view_name,
            index_names=index_names,
            user_indexes=list(self.user_indexes),
        )

    def _append_aux_stat_target_cols(
        self,
        target_cols: List[str],
        select_exprs: List[str],
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        ekey_to_item: Dict[str, SelectItem],
        *,
        qualify_join: bool = False,
        include_distinct_keyword: bool = False,
    ) -> List[str]:
        """Append missing auxiliary stat columns and return quoted target column names."""
        # Compare quoted forms so visible columns stored pre-quoted in stat maps
        # (e.g. reserved keywords like "order") match unquoted entries in target_cols.
        already_in_target_q = {self._q(c) for c in target_cols}

        def _eff(it: SelectItem) -> str:
            base = self._effective_agg_value_expr(it, record_prefix=None)
            return self._qualify_join_expr(base) if qualify_join else base

        for ekey, cnt_col in col_nonnull_count_map.items():
            q_cnt = self._q(cnt_col)
            if q_cnt not in already_in_target_q:
                it = ekey_to_item[ekey]
                dist = "DISTINCT " if (include_distinct_keyword and it.is_distinct) else ""
                target_cols.append(cnt_col)
                select_exprs.append(f"COUNT({dist}{_eff(it)})")
                already_in_target_q.add(q_cnt)

        for ekey, sum_col in col_sum_map.items():
            q_sum = self._q(sum_col)
            if q_sum not in already_in_target_q:
                it = ekey_to_item[ekey]
                dist = "DISTINCT " if (include_distinct_keyword and it.is_distinct) else ""
                target_cols.append(sum_col)
                # Hidden sums (AVG/VAR helpers) are REAL on SQLite. TOTAL is the
                # same value as SUM but never raises "integer overflow", which
                # native AVG/VAR do not raise either.
                hidden_agg = "TOTAL" if self.dialect == Dialect.SQLITE else "SUM"
                select_exprs.append(f"{hidden_agg}({dist}{_eff(it)})")
                already_in_target_q.add(q_sum)

        for ekey, sum2_col in col_sum2_map.items():
            q_sum2 = self._q(sum2_col)
            if q_sum2 not in already_in_target_q:
                it = ekey_to_item[ekey]
                eff = _eff(it)
                target_cols.append(sum2_col)
                if self.dialect == Dialect.SQLITE:
                    select_exprs.append(self._sqlite_m2_agg_sql(it, eff_override=eff))
                else:
                    select_exprs.append(f"SUM({self._var_sq_sql(eff)})")
                already_in_target_q.add(q_sum2)

        for ekey, tcnt_col in col_true_cnt_map.items():
            q_tcnt = self._q(tcnt_col)
            if q_tcnt not in already_in_target_q:
                it = ekey_to_item[ekey]
                eff = _eff(it)
                target_cols.append(tcnt_col)
                select_exprs.append(
                    f"COALESCE(SUM(CASE WHEN ({eff}) IS NOT NULL AND ({eff}) THEN 1 ELSE 0 END), 0)"
                )
                already_in_target_q.add(q_tcnt)

        for ekey, acnt_col in self._sqlite_acnt_map().items():
            q_acnt = self._q(acnt_col)
            if q_acnt not in already_in_target_q:
                eff = _eff(ekey_to_item[ekey])
                target_cols.append(acnt_col)
                select_exprs.append(
                    f"COALESCE(SUM({self._sqlite_is_approx_value_sql(eff)}), 0)"
                )
                already_in_target_q.add(q_acnt)

        for ekey, (sumpos_col, sumneg_col) in self._sqlite_sumpn_map().items():
            eff = _eff(ekey_to_item[ekey])
            # Summed over the rows, which also bounds the sums over the distinct
            # values of a DISTINCT SUM from above; its first recompute makes them exact.
            for col_name, is_pos in ((sumpos_col, True), (sumneg_col, False)):
                q_sp = self._q(col_name)
                if q_sp not in already_in_target_q:
                    target_cols.append(col_name)
                    select_exprs.append(self._sqlite_sum_part_agg_sql(eff, positive=is_pos))
                    already_in_target_q.add(q_sp)

        if self._sqlite_dirty_needed() and self._q(self._SQLITE_DIRTY_COL) not in already_in_target_q:
            # A SQLite SUM that is not certain is stored as the UNRESOLVED
            # marker; mark the row dirty so the dirty recompute resolves it.
            unresolved = [
                f"({self._sql_backfill_agg_expr(it)}) IS {self._SQLITE_SUM_UNRESOLVED}"
                for it in self._working_select_items
                if it.is_aggregate and self._is_sqlite_resolved_sum(it) and not it.is_distinct
            ]
            if unresolved:
                target_cols.append(self._SQLITE_DIRTY_COL)
                select_exprs.append(f"(CASE WHEN {' OR '.join(unresolved)} THEN 1 ELSE 0 END)")
                already_in_target_q.add(self._q(self._SQLITE_DIRTY_COL))
        # An inserted group starts without the raise flag; the dirty
        # recompute (or the population's inline resolution) sets it.
        for flag in getattr(self, "_sqlite_sum_raise_cols", {}).values():
            if self._q(flag) not in already_in_target_q:
                target_cols.append(flag)
                select_exprs.append("0")
                already_in_target_q.add(self._q(flag))

        return [self._q(c) for c in target_cols]

    def _build_initial_populate_and_inc_spec_tier1(
        self,
        mv_table: str,
        count_star_alias: Optional[str],
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
    ) -> Tuple[List[str], IncrementalBackfillSpec]:
        stmts: List[str] = []
        has_nullable_grp = self._has_nullable_group_col()
        use_pg_nnd = self._pg_use_native_nnd_key()
        base_alias = (
            self.view.joins[0].alias
            if len(self.view.joins) == 1
            and self.view.joins[0].alias
            and self.view.joins[0].alias.lower() != self.view.base_table.lower()
            else None
        )
        q_base_t = (
            f"{self._q_source(self.view.base_table)} AS {self._q(base_alias)}"
            if base_alias
            else self._q_source(self.view.base_table)
        )
        pk_cols = self._tier1_pk_cols()
        work_items = self._working_select_items
        grp_exprs = self._effective_group_by_exprs

        for ekey, (aux_tbl, rep_item, _) in distinct_aux_tables.items():
            eff = self._effective_agg_value_expr(rep_item, record_prefix=None)
            dist_cols: List[str] = []
            dist_sel: List[str] = []
            dist_grp: List[str] = []
            if not grp_exprs:
                dist_cols.append("__mv_global_id")
                dist_sel.append("1")
            elif has_nullable_grp and not use_pg_nnd:
                dist_cols.append("__mv_pk")
                dist_sel.append(self._canonical_group_pk_expr(grp_exprs, key_types=self._group_key_output_types()))
                dist_grp.extend(self._group_by_exprs_for_query(grp_exprs, include_canonical_pk=True, key_types=self._group_key_output_types()))
            else:
                for g_expr in grp_exprs:
                    dist_cols.append(self._group_col_alias(g_expr))
                    dist_sel.append(g_expr)
                    dist_grp.append(g_expr)
            dist_cols.extend(["__val", "__ref_cnt"])
            dist_sel.extend([eff, "COUNT(*)"])
            dist_grp.append(eff)

            w_parts: List[str] = []
            if self.view.where_clause:
                w_parts.append(f"({self.view.where_clause})")
            if self.dialect == Dialect.POSTGRES:
                w_parts.append(f"({eff}) IS DISTINCT FROM NULL")
            else:
                w_parts.append(f"({eff}) IS NOT NULL")
            where_sql = f"\nWHERE {' AND '.join(w_parts)}"
            group_sql = f"\nGROUP BY {', '.join(dist_grp)}"
            stmts.append(
                f"INSERT INTO {aux_tbl} ({', '.join(self._q(c) for c in dist_cols)})\n"
                f"SELECT {', '.join(dist_sel)}\n"
                f"FROM {q_base_t}{where_sql}{group_sql};"
            )

        target_cols: List[str] = []
        select_exprs: List[str] = []

        if not grp_exprs:
            target_cols.append("__mv_global_id")
            select_exprs.append("1")
        elif has_nullable_grp and not use_pg_nnd:
            target_cols.append("__mv_pk")
            select_exprs.append(self._canonical_group_pk_expr(grp_exprs, key_types=self._group_key_output_types()))

        non_agg_aliases_lower = {
            item.alias.lower() for item in work_items if not item.is_aggregate
        }
        seen_hidden: Set[str] = set()
        for g_expr in grp_exprs:
            mv_col = self._group_col_alias(g_expr)
            if mv_col.lower() not in non_agg_aliases_lower and mv_col.lower() not in seen_hidden:
                seen_hidden.add(mv_col.lower())
                target_cols.append(mv_col)
                select_exprs.append(g_expr)

        for item in work_items:
            if self._is_reader_derived_avg_item(item):
                continue
            target_cols.append(item.alias)
            if not item.is_aggregate:
                select_exprs.append(self._rewrite_expr_for_record(item.raw_expr, None))
            else:
                select_exprs.append(self._sql_backfill_agg_expr(item))

        if count_star_alias is None:
            target_cols.append(row_count_col)
            select_exprs.append("COUNT(*)")

        ekey_to_item: Dict[str, SelectItem] = {
            expr_key_fn(it): it for it in work_items if it.is_aggregate
        }
        q_target_cols = self._append_aux_stat_target_cols(
            target_cols=target_cols,
            select_exprs=select_exprs,
            col_nonnull_count_map=col_nonnull_count_map,
            col_sum_map=col_sum_map,
            col_sum2_map=col_sum2_map,
            col_true_cnt_map=col_true_cnt_map,
            ekey_to_item=ekey_to_item,
            qualify_join=False,
            include_distinct_keyword=True,
        )

        norm_where = self._rewrite_expr_for_record(self.view.where_clause, None) if self.view.where_clause else None
        where_sql = f"\nWHERE {norm_where}" if norm_where else ""
        if grp_exprs:
            norm_grps = [self._rewrite_expr_for_record(g, None) for g in grp_exprs]
            grp_for_q = self._group_by_exprs_for_query(
                norm_grps, include_canonical_pk=(has_nullable_grp and not use_pg_nnd), key_types=self._group_key_output_types()
            )
            group_sql = f"\nGROUP BY {', '.join(grp_for_q)}"
            having_sql = ""
        else:
            group_sql = ""
            having_sql = ""

        sel_kw = self._mysql_groupby_select_keyword()
        main_backfill_sql = (
            f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
            f"{sel_kw} {', '.join(select_exprs)}\n"
            f"FROM {q_base_t}{where_sql}{group_sql}{having_sql};"
        )
        resolved_select = self._sqlite_resolved_insert_select(q_target_cols, select_exprs)
        if resolved_select is not None:
            head, tail = resolved_select
            main_backfill_sql = (
                f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                f"{head}FROM {q_base_t}{where_sql}{group_sql}{having_sql}{tail};"
            )
        stmts.append(main_backfill_sql)

        has_holistic_or_distinct = bool(distinct_aux_tables) or self._has_holistic_or_distinct_aggs()

        pk_col = None if has_holistic_or_distinct else self._resolve_pk_range_column(allow_sqlite_rowid=True)
        if pk_col is not None:
            q_pk_col = self._quote_pk_range_col(pk_col)
            q_pk_ref = f"{self._q(base_alias) if base_alias else q_base_t}.{q_pk_col}"
            is_pg_merge = (self.dialect == Dialect.POSTGRES and self.engine_version.supports_pg_merge)
            is_mysql_alias = (self.dialect == Dialect.MYSQL and self.engine_version.supports_mysql_row_alias_upsert)
            incoming_alias = "__mv_src" if (is_pg_merge or is_mysql_alias) else None
            q_pk_cols = [self._q(c) for c in pk_cols]
            aliased_select_exprs = [
                f"{expr} AS {col}" for expr, col in zip(select_exprs, q_target_cols)
            ]

            def chunk_upsert(script: bool) -> BoundSQL:
                from_part, where_part = self._pk_range_clauses(
                    q_base_t, q_pk_col, q_pk_ref, self.view.where_clause, script
                )
                # The script's chunk over no rows must not insert the global group.
                having = "\nHAVING COUNT(*) > 0" if script and not grp_exprs and self.dialect != Dialect.SQLITE else having_sql
                merge_assignments = self._build_tier1_chunk_merge_assignments(
                    mv_table=mv_table,
                    row_count_col=row_count_col,
                    col_nonnull_count_map=col_nonnull_count_map,
                    col_sum_map=col_sum_map,
                    col_sum2_map=col_sum2_map,
                    col_true_cnt_map=col_true_cnt_map,
                    expr_key_fn=expr_key_fn,
                    use_mysql_values=(self.dialect == Dialect.MYSQL and not is_mysql_alias),
                    incoming_alias=incoming_alias,
                    sqlite_chunk_filter=self._sqlite_chunk_rows_filter(
                        pk_col, SCRIPT_SQLITE_FOLDED_UPPER if script else sqlite_placeholder(CHUNK_UPPER.index)
                    ),
                )
                if self.dialect == Dialect.MYSQL:
                    if is_mysql_alias:
                        return bound_sql(
                            f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                            f"SELECT * FROM (\n"
                            f"    {sel_kw} {', '.join(aliased_select_exprs)}\n"
                            "    FROM ", from_part, "\n"
                            "    WHERE ", where_part, f"{group_sql}{having}\n"
                            f") AS __mv_src\n"
                            f"ON DUPLICATE KEY UPDATE\n"
                            f"    {', '.join(merge_assignments)};"
                        )
                    else:
                        return bound_sql(
                            f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                            f"{sel_kw} {', '.join(select_exprs)}\n"
                            "FROM ", from_part, "\n"
                            "WHERE ", where_part, f"{group_sql}{having}\n"
                            f"ON DUPLICATE KEY UPDATE\n"
                            f"    {', '.join(merge_assignments)};"
                        )
                elif is_pg_merge:
                    merge_on = " AND ".join(
                        self._pg_nnd_key_eq(f"{mv_table}.{c}", f"__mv_src.{c}") if use_pg_nnd else f"{mv_table}.{c} = __mv_src.{c}"
                        for c in q_pk_cols
                    )
                    return bound_sql(
                        f"MERGE INTO {mv_table}\n"
                        f"USING (\n"
                        f"    SELECT {', '.join(aliased_select_exprs)}\n"
                        "    FROM ", from_part, "\n"
                        "    WHERE ", where_part, f"{group_sql}{having_sql}\n"
                        f") AS __mv_src\n"
                        f"ON ({merge_on})\n"
                        f"WHEN MATCHED THEN\n"
                        f"    UPDATE SET\n"
                        f"        {', '.join(merge_assignments)}\n"
                        f"WHEN NOT MATCHED THEN\n"
                        f"    INSERT ({', '.join(q_target_cols)})\n"
                        f"    VALUES ({', '.join(f'__mv_src.{c}' for c in q_target_cols)});"
                    )
                else:
                    return bound_sql(
                        f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                        f"SELECT {', '.join(select_exprs)}\n"
                        "FROM ", from_part, "\n"
                        "WHERE ", where_part, f"{group_sql}{having}\n"
                        f"ON CONFLICT ({', '.join(q_pk_cols)}) DO UPDATE SET\n"
                        f"    {', '.join(merge_assignments)};"
                    )

            follow_ups: List[BoundSQL] = []
            dirty_chunk_stmt = self._sqlite_recompute_dirty_stmt(
                mv_table, None, col_sum_map, expr_key_fn,
                rows_filter=self._sqlite_chunk_rows_filter(pk_col, sqlite_placeholder(CHUNK_UPPER.index)),
            )
            if dirty_chunk_stmt:
                follow_ups.append(bound_sql(dirty_chunk_stmt))
            pgmy_chunk_stmt = self._pgmy_chunk_recompute_stmt(mv_table, pk_col, script=False)
            if pgmy_chunk_stmt:
                follow_ups.append(pgmy_chunk_stmt)
            pgmy_script_stmt = self._pgmy_chunk_recompute_stmt(mv_table, pk_col, script=True)
            inc_spec = self._pk_range_backfill_spec(
                pk_col,
                chunk_upsert,
                follow_ups,
                [pgmy_script_stmt.substitute()] if pgmy_script_stmt else [],
            )
        elif grp_exprs and not (use_pg_nnd or self._pg_group_keys_have_nondet_collation(grp_exprs)):
            grp_expr = self._canonical_group_pk_expr(grp_exprs, key_types=self._group_key_output_types())
            w_grp = f" WHERE {self.view.where_clause}" if self.view.where_clause else ""
            dist_grp_query = (
                f"SELECT DISTINCT {grp_expr} AS __gkey FROM {q_base_t}{w_grp} ORDER BY __gkey"
            )
            chunk_templates: List[BoundSQL] = []
            for ekey, (aux_tbl, rep_item, _) in distinct_aux_tables.items():
                eff = self._effective_agg_value_expr(rep_item, record_prefix=None)
                dist_cols = [
                    *pk_cols,
                    "__val",
                    "__ref_cnt",
                ]
                dist_sel = []
                dist_grp_list = []
                if has_nullable_grp:
                    dist_sel.append(grp_expr)
                    dist_grp_list.extend(
                        self._group_by_exprs_for_query(grp_exprs, include_canonical_pk=True, key_types=self._group_key_output_types())
                    )
                else:
                    for g_expr in grp_exprs:
                        dist_sel.append(g_expr)
                        dist_grp_list.append(g_expr)
                dist_sel.extend([eff, "COUNT(*)"])
                dist_grp_list.append(eff)
                dist_cols_flat = [*pk_cols, "__val", "__ref_cnt"]
                q_dist_cols = [self._q(c) for c in dist_cols]
                q_pk_cols = [self._q(c) for c in pk_cols]
                q_dist_cols_flat = [self._q(c) for c in dist_cols_flat]
                dist_aliased_sel = [
                    f"{expr} AS {col}" for expr, col in zip(dist_sel, q_dist_cols_flat)
                ]
                w_p = [f"({eff}) IS NOT NULL", f"({grp_expr}) IN ("]
                if self.view.where_clause:
                    w_p.insert(0, f"({self.view.where_clause})")
                keyed_where = bound_sql(" AND ".join(w_p), Slot.EVERY, ")")
                if self.dialect == Dialect.MYSQL:
                    if self.engine_version.supports_mysql_row_alias_upsert:
                        chunk_templates.append(bound_sql(
                            f"INSERT INTO {aux_tbl} ({', '.join(q_dist_cols)})\n"
                            f"SELECT * FROM (\n"
                            f"    SELECT {', '.join(dist_aliased_sel)}\n"
                            f"    FROM {q_base_t}\n"
                            "    WHERE ", keyed_where, "\n"
                            f"    GROUP BY {', '.join(dist_grp_list)}\n"
                            f") AS __mv_src\n"
                            f"ON DUPLICATE KEY UPDATE {self._q('__ref_cnt')} = __mv_src.{self._q('__ref_cnt')};"
                        ))
                    else:
                        chunk_templates.append(bound_sql(
                            f"INSERT INTO {aux_tbl} ({', '.join(q_dist_cols)})\n"
                            f"SELECT {', '.join(dist_sel)}\n"
                            f"FROM {q_base_t}\n"
                            "WHERE ", keyed_where, "\n"
                            f"GROUP BY {', '.join(dist_grp_list)}\n"
                            f"ON DUPLICATE KEY UPDATE {self._q('__ref_cnt')} = VALUES({self._q('__ref_cnt')});"
                        ))
                elif self.dialect == Dialect.POSTGRES and self.engine_version.supports_pg_merge:
                    chunk_templates.append(bound_sql(
                        f"MERGE INTO {aux_tbl}\n"
                        f"USING (\n"
                        f"    SELECT {', '.join(dist_aliased_sel)}\n"
                        f"    FROM {q_base_t}\n"
                        "    WHERE ", keyed_where, "\n"
                        f"    GROUP BY {', '.join(dist_grp_list)}\n"
                        f") AS __mv_src\n"
                        f"ON ({' AND '.join(f'{aux_tbl}.{c} = __mv_src.{c}' for c in q_pk_cols)} AND {aux_tbl}.__val = __mv_src.__val)\n"
                        f"WHEN MATCHED THEN\n"
                        f"    UPDATE SET __ref_cnt = __mv_src.__ref_cnt\n"
                        f"WHEN NOT MATCHED THEN\n"
                        f"    INSERT ({', '.join(q_dist_cols)})\n"
                        f"    VALUES ({', '.join(f'__mv_src.{c}' for c in q_dist_cols_flat)});"
                    ))
                else:
                    q_aux_conflict_cols = [self._q(c) for c in [*pk_cols, "__val"]]
                    aux_conflict = f"\nON CONFLICT ({', '.join(q_aux_conflict_cols)}) DO UPDATE SET {self._q('__ref_cnt')} = excluded.{self._q('__ref_cnt')}"
                    chunk_templates.append(bound_sql(
                        f"INSERT INTO {aux_tbl} ({', '.join(q_dist_cols)})\n"
                        f"SELECT {', '.join(dist_sel)}\n"
                        f"FROM {q_base_t}\n"
                        "WHERE ", keyed_where, "\n"
                        f"GROUP BY {', '.join(dist_grp_list)}{aux_conflict};"
                    ))
            w_main = [f"({grp_expr}) IN ("]
            if self.view.where_clause:
                w_main.insert(0, f"({self.view.where_clause})")
            keyed_main_where = bound_sql(" AND ".join(w_main), Slot.EVERY, ")")
            q_pk_cols = [self._q(c) for c in pk_cols]
            q_pk_set = set(q_pk_cols)
            non_pk_target = [c for c in q_target_cols if c not in q_pk_set] or list(q_pk_cols)
            aliased_main_sel = [f"{expr} AS {col}" for expr, col in zip(select_exprs, q_target_cols)]
            if self.dialect == Dialect.MYSQL:
                if self.engine_version.supports_mysql_row_alias_upsert:
                    main_conflict = f"\nON DUPLICATE KEY UPDATE {', '.join(f'{c} = __mv_src.{c}' for c in non_pk_target)}"
                    chunk_templates.append(bound_sql(
                        f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                        f"SELECT * FROM (\n"
                        f"    SELECT {', '.join(aliased_main_sel)}\n"
                        f"    FROM {q_base_t}\n"
                        "    WHERE ", keyed_main_where, f"{group_sql}{having_sql}\n"
                        f") AS __mv_src{main_conflict};"
                    ))
                else:
                    main_conflict = f"\nON DUPLICATE KEY UPDATE {', '.join(f'{c} = VALUES({c})' for c in non_pk_target)}"
                    chunk_templates.append(bound_sql(
                        f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                        f"SELECT {', '.join(select_exprs)}\n"
                        f"FROM {q_base_t}\n"
                        "WHERE ", keyed_main_where, f"{group_sql}{having_sql}{main_conflict};"
                    ))
            elif self.dialect == Dialect.POSTGRES and self.engine_version.supports_pg_merge:
                chunk_templates.append(bound_sql(
                    f"MERGE INTO {mv_table}\n"
                    f"USING (\n"
                    f"    SELECT {', '.join(aliased_main_sel)}\n"
                    f"    FROM {q_base_t}\n"
                    "    WHERE ", keyed_main_where, f"{group_sql}{having_sql}\n"
                    f") AS __mv_src\n"
                    f"ON ({' AND '.join(f'{mv_table}.{c} = __mv_src.{c}' for c in q_pk_cols)})\n"
                    f"WHEN MATCHED THEN\n"
                    f"    UPDATE SET {', '.join(f'{c} = __mv_src.{c}' for c in non_pk_target)}\n"
                    f"WHEN NOT MATCHED THEN\n"
                    f"    INSERT ({', '.join(q_target_cols)})\n"
                    f"    VALUES ({', '.join(f'__mv_src.{c}' for c in q_target_cols)});"
                ))
            else:
                main_conflict = f"\nON CONFLICT ({', '.join(q_pk_cols)}) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in non_pk_target)}"
                gk_from = bound_sql(f"FROM {q_base_t}\nWHERE ", keyed_main_where, f"{group_sql}{having_sql}")
                resolved = self._sqlite_resolved_insert_select(q_target_cols, select_exprs)
                gk_head, gk_tail = resolved or (f"SELECT {', '.join(select_exprs)}\n", "")
                chunk_templates.append(bound_sql(
                    f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n",
                    gk_head, gk_from, f"{gk_tail}{main_conflict};"
                ))
            inc_spec = IncrementalBackfillSpec(
                mode="group_key_batch",
                distinct_group_query=dist_grp_query,
                chunk_sql_templates=chunk_templates,
            )
        else:
            inc_spec = IncrementalBackfillSpec(mode="offset_batch")

        return stmts, inc_spec

    def _build_tier1_chunk_merge_assignments(
        self,
        mv_table: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        expr_key_fn: Callable[[SelectItem], str],
        use_mysql_values: bool = False,
        incoming_alias: Optional[str] = None,
        sqlite_chunk_filter: Optional[str] = None,
    ) -> List[str]:
        assignments: List[str] = []
        updated: Set[str] = set()
        work_items = self._working_select_items
        ekey_to_item_m: Dict[str, SelectItem] = {
            expr_key_fn(it): it for it in work_items if it.is_aggregate
        }

        def _incoming(col: str) -> str:
            qc = self._q(col)
            if incoming_alias:
                return f"{incoming_alias}.{qc}"
            return f"VALUES({qc})" if use_mysql_values else f"excluded.{qc}"

        acnt_map = self._sqlite_acnt_map()
        sumpn_map = self._sqlite_sumpn_map()
        col_to_ekey = {self._q(c): k for k, c in col_sum_map.items()}
        merge_fold_conds: List[str] = []

        def _merged_sum(col: str, item: Optional[SelectItem] = None, *, total: bool = False) -> str:
            qc = self._q(col)
            inc = _incoming(qc)
            folded = (
                f"(CASE WHEN {inc} IS NULL THEN {mv_table}.{qc} "
                f"WHEN {mv_table}.{qc} IS NULL THEN {inc} "
                f"ELSE {mv_table}.{qc} + {inc} END)"
            )
            ekey = expr_key_fn(item) if item is not None else col_to_ekey.get(qc)
            if ekey is None:
                return folded
            if item is None:
                item = ekey_to_item_m[ekey]
            if ekey not in acnt_map and not self._sqlite_strict_integer_aggregate_arg(item):
                return folded
            # Exact only while both sides are integer-only and below 2**52 when
            # stored with REAL affinity; otherwise recompute the whole group
            # natively (idempotent, so concurrent trigger recomputes and later
            # chunks converge to the native aggregate when the backfill ends).
            q_acnt = self._q(acnt_map[ekey]) if ekey in acnt_map else None
            counter_guard = (
                f"{mv_table}.{q_acnt} = 0 AND {_incoming(q_acnt)} = 0 AND "
                if q_acnt is not None else ""
            )
            sumpn_guard = ""
            if ekey in sumpn_map and self._sqlite_sum_raise_col(col) is not None:
                q_sp = self._q(sumpn_map[ekey][0])
                q_sn = self._q(sumpn_map[ekey][1])
                sumpn_guard = (
                    f" AND {self._sqlite_sat_add_safe_cond(f'{mv_table}.{q_sp}', _incoming(q_sp))}"
                    f" AND {self._sqlite_sat_add_safe_cond(f'{mv_table}.{q_sn}', _incoming(q_sn))}"
                )
            cond = (
                f"({counter_guard}"
                f"((typeof({mv_table}.{qc}) IN ('integer', 'null') AND typeof({inc}) IN ('integer', 'null') "
                f"AND typeof({folded}) IN ('integer', 'null'){sumpn_guard}) OR "
                f"(typeof({mv_table}.{qc}) = 'real' AND "
                f"ABS(1.0 * COALESCE({mv_table}.{qc}, 0)) + ABS(1.0 * COALESCE({inc}, 0)) < {self._SQLITE_EXACT_FLOAT_LIMIT}))"
                f"{self._sqlite_sum_raise_guard(mv_table, col)})"
            )
            # Fold only when provably exact; otherwise keep the row and mark it
            # dirty. The chunk's follow-up statement recomputes dirty groups
            # over exactly the rows folded so far (never rows of later chunks,
            # which would be folded again when their chunk is merged).
            merge_fold_conds.append(cond)
            return f"(CASE WHEN {cond} THEN {folded} ELSE {mv_table}.{qc} END)"

        def _merged_sum2(ekey: str, sum2_col: str) -> str:
            q_sum2 = self._q(sum2_col)
            if self.dialect != Dialect.SQLITE:
                return _merged_sum(q_sum2)
            cnt_c = self._q(col_nonnull_count_map[ekey])
            sum_c = self._q(col_sum_map[ekey])
            inc_cnt = _incoming(cnt_c)
            inc_sum = _incoming(sum_c)
            inc_m2 = _incoming(q_sum2)
            d_mu = f"(((1.0 * {inc_sum}) / {inc_cnt}) - ((1.0 * {mv_table}.{sum_c}) / {mv_table}.{cnt_c}))"
            return (
                f"(CASE WHEN {inc_cnt} <= 0 OR {inc_m2} IS NULL THEN {mv_table}.{q_sum2} "
                f"WHEN {mv_table}.{cnt_c} <= 0 OR {mv_table}.{q_sum2} IS NULL THEN {inc_m2} "
                f"ELSE {mv_table}.{q_sum2} + {inc_m2} + ({d_mu} * {d_mu} * ((1.0 * {mv_table}.{cnt_c} * {inc_cnt}) / ({mv_table}.{cnt_c} + {inc_cnt}))) END)"
            )

        for item in work_items:
            if not item.is_aggregate or self._is_reader_derived_avg_item(item):
                continue
            c = self._q(item.alias)
            updated.add(c)
            ekey = expr_key_fn(item)
            inc_c = _incoming(c)
            if self._pgmy_native_recompute_item(item):
                # Recomputed by the chunk's follow-up locking statement. MySQL
                # and MariaDB keep an unassigned column, so the self-assignment
                # would only add an expression to every chunk statement.
                if self.dialect != Dialect.MYSQL:
                    assignments.append(f"{c} = {mv_table}.{c}")
            elif item.agg_func == AggFunc.TOTAL and (
                ekey in acnt_map or self._sqlite_strict_integer_aggregate_arg(item)
            ):
                assignments.append(f"{c} = {_merged_sum(c, item, total=True)}")
            elif item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL, AggFunc.TOTAL):
                assignments.append(f"{c} = {mv_table}.{c} + {inc_c}")
            elif item.agg_func == AggFunc.SUM:
                assignments.append(f"{c} = {_merged_sum(c, item)}")
            elif item.agg_func == AggFunc.AVG:
                if self._requires_native_avg_recompute(item):
                    # The native AVG result family is not reproduced by a
                    # SUM/COUNT fold for integer inputs (PostgreSQL integer
                    # division truncates) or for engine-specific DECIMAL scale.
                    recomputed = self._build_recompute_subquery_raw(item, mv_table)
                    assignments.append(f"{c} = {recomputed}")
                else:
                    cnt_c = self._q(col_nonnull_count_map[ekey])
                    sum_c = self._q(col_sum_map[ekey])
                    new_cnt = f"({mv_table}.{cnt_c} + {_incoming(cnt_c)})"
                    new_sum = _merged_sum(sum_c, item)
                    derived = self._avg_from_sum_count_sql(item, new_sum, new_cnt)
                    assignments.append(
                        f"{c} = CASE WHEN {new_cnt} = 0 THEN NULL ELSE {derived} END"
                    )
            elif item.agg_func in (
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                if self.dialect == Dialect.SQLITE and sqlite_chunk_filter is not None:
                    recomputed = self._build_native_group_recompute(
                        self._sql_backfill_agg_expr(item),
                        mv_table,
                        processed_only=False,
                        rows_filter=sqlite_chunk_filter,
                    )
                else:
                    recomputed = self._build_recompute_subquery_raw(item, mv_table)
                assignments.append(f"{c} = {recomputed}")
            elif item.agg_func == AggFunc.MIN:
                assignments.append(
                    f"{c} = CASE WHEN {inc_c} IS NULL THEN {mv_table}.{c} "
                    f"WHEN {mv_table}.{c} IS NULL OR {inc_c} < {mv_table}.{c} "
                    f"THEN {inc_c} ELSE {mv_table}.{c} END"
                )
            elif item.agg_func == AggFunc.MAX:
                assignments.append(
                    f"{c} = CASE WHEN {inc_c} IS NULL THEN {mv_table}.{c} "
                    f"WHEN {mv_table}.{c} IS NULL OR {inc_c} > {mv_table}.{c} "
                    f"THEN {inc_c} ELSE {mv_table}.{c} END"
                )
            elif item.agg_func == AggFunc.BIT_AND:
                assignments.append(
                    f"{c} = CASE WHEN {inc_c} IS NULL THEN {mv_table}.{c} "
                    f"WHEN {mv_table}.{c} IS NULL THEN {inc_c} "
                    f"ELSE ({mv_table}.{c} & {inc_c}) END"
                )
            elif item.agg_func == AggFunc.BIT_OR:
                assignments.append(
                    f"{c} = CASE WHEN {inc_c} IS NULL THEN {mv_table}.{c} "
                    f"WHEN {mv_table}.{c} IS NULL THEN {inc_c} "
                    f"ELSE ({mv_table}.{c} | {inc_c}) END"
                )
            elif item.agg_func == AggFunc.BIT_XOR:
                xor_e = self._bitwise_xor_sql(f"{mv_table}.{c}", f"({inc_c})")
                assignments.append(
                    f"{c} = CASE WHEN {inc_c} IS NULL THEN {mv_table}.{c} "
                    f"WHEN {mv_table}.{c} IS NULL THEN {inc_c} "
                    f"ELSE {xor_e} END"
                )
            elif item.agg_func == AggFunc.BOOL_AND:
                cnt_c = self._q(col_nonnull_count_map[ekey])
                tcnt_c = self._q(col_true_cnt_map[ekey])
                new_cnt = f"({mv_table}.{cnt_c} + {_incoming(cnt_c)})"
                new_tcnt = f"({mv_table}.{tcnt_c} + {_incoming(tcnt_c)})"
                t_lit = "TRUE" if self.dialect == Dialect.POSTGRES else "1"
                f_lit = "FALSE" if self.dialect == Dialect.POSTGRES else "0"
                assignments.append(
                    f"{c} = CASE WHEN {new_cnt} = 0 THEN NULL "
                    f"WHEN {new_cnt} = {new_tcnt} THEN {t_lit} ELSE {f_lit} END"
                )
            elif item.agg_func == AggFunc.BOOL_OR:
                cnt_c = self._q(col_nonnull_count_map[ekey])
                tcnt_c = self._q(col_true_cnt_map[ekey])
                new_cnt = f"({mv_table}.{cnt_c} + {_incoming(cnt_c)})"
                new_tcnt = f"({mv_table}.{tcnt_c} + {_incoming(tcnt_c)})"
                t_lit = "TRUE" if self.dialect == Dialect.POSTGRES else "1"
                f_lit = "FALSE" if self.dialect == Dialect.POSTGRES else "0"
                assignments.append(
                    f"{c} = CASE WHEN {new_cnt} = 0 THEN NULL "
                    f"WHEN {new_tcnt} > 0 THEN {t_lit} ELSE {f_lit} END"
                )

        q_row_count_col = self._q(row_count_col)
        if q_row_count_col not in updated:
            assignments.append(f"{q_row_count_col} = {mv_table}.{q_row_count_col} + {_incoming(q_row_count_col)}")
            updated.add(q_row_count_col)

        for cnt_c in col_nonnull_count_map.values():
            q_cnt_c = self._q(cnt_c)
            if q_cnt_c not in updated:
                assignments.append(f"{q_cnt_c} = {mv_table}.{q_cnt_c} + {_incoming(q_cnt_c)}")
                updated.add(q_cnt_c)
        for sum_c in col_sum_map.values():
            q_sum_c = self._q(sum_c)
            if q_sum_c not in updated:
                assignments.append(f"{q_sum_c} = {_merged_sum(q_sum_c)}")
                updated.add(q_sum_c)
        for ekey, sum2_c in col_sum2_map.items():
            q_sum2_c = self._q(sum2_c)
            if q_sum2_c not in updated:
                assignments.append(f"{q_sum2_c} = {_merged_sum2(ekey, q_sum2_c)}")
                updated.add(q_sum2_c)
        for tcnt_c in col_true_cnt_map.values():
            q_tcnt_c = self._q(tcnt_c)
            if q_tcnt_c not in updated:
                assignments.append(f"{q_tcnt_c} = {mv_table}.{q_tcnt_c} + {_incoming(q_tcnt_c)}")
                updated.add(q_tcnt_c)
        for acnt_c in acnt_map.values():
            q_acnt_c = self._q(acnt_c)
            if q_acnt_c not in updated:
                assignments.append(f"{q_acnt_c} = {mv_table}.{q_acnt_c} + {_incoming(q_acnt_c)}")
                updated.add(q_acnt_c)
        for sumpos_c, sumneg_c in sumpn_map.values():
            for col_c in (sumpos_c, sumneg_c):
                q_sp_c = self._q(col_c)
                if q_sp_c not in updated:
                    assignments.append(
                        f"{q_sp_c} = {self._sqlite_sat_add_sql(f'{mv_table}.{q_sp_c}', _incoming(q_sp_c))}"
                    )
                    updated.add(q_sp_c)
        if self._sqlite_dirty_needed():
            assignments.append(self._sqlite_dirty_fold_assignment(mv_table, merge_fold_conds))

        derived_aliases = {
            self._q(it.alias)
            for it in work_items
            if it.is_aggregate
            and it.agg_func
            in (
                AggFunc.AVG,
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
                AggFunc.BOOL_AND,
                AggFunc.BOOL_OR,
            )
        }
        return [
            a for a in assignments if a.split("=")[0].strip() in derived_aliases
        ] + [
            a for a in assignments if a.split("=")[0].strip() not in derived_aliases
        ]

    def _build_recompute_subquery_raw(
        self, item: SelectItem, record_prefix: str, processed_only: bool = False, *, native_sum: bool = False
    ) -> str:
        """Native per-group recomputation of ``item``.

        ``processed_only`` excludes the source rows inside an active pk-range
        backfill window, which the maintenance triggers skip and the backfill
        folds later (``_build_native_group_recompute`` does the same). A
        trigger-side recompute must not read them: the backing row's folded
        counts and sums do not include them yet, and if such a row is deleted
        or leaves the group before its chunk runs, no chunk recomputes the
        group again and the value would keep the row.
        """
        def _group_record_expr(group_expr: str) -> str:
            # Chunk-fold recomputation reads the current aggregate row from the
            # backing table. A projected group expression may have a different
            # stored alias (for example COALESCE(sub_cat, 'UNK') AS sc_norm),
            # so correlate against that stored column rather than the original
            # base-table column, which does not exist in the backing table.
            if record_prefix == self._backing_table_name():
                return f"{record_prefix}.{self._q(self._group_col_alias(group_expr))}"
            return self._rewrite_expr_for_record(group_expr, record_prefix)

        if getattr(self, "_alg_mode", None) == "union_all_agg":
            inner_u = getattr(self, "_union_all_inner_sql", "")
            if self.dialect == Dialect.MYSQL:
                inner_u = self._mysql_apply_locking_read(inner_u)
            u_alias = self._q(getattr(self, "_union_all_sub_alias", "__mv_u"))
            orig_item = getattr(self, "_uall_orig_item_map", {}).get(id(item), item)
            orig_grps = getattr(self, "_uall_orig_grp_exprs", self._effective_group_by_exprs)
            u_conds: List[str] = []
            if self.view.where_clause:
                u_conds.append(f"({self.view.where_clause})")
            u_nullable: List[Tuple[str, str]] = []
            for orig_g, branch_g in zip(orig_grps, self._effective_group_by_exprs):
                rhs_g = _group_record_expr(branch_g)
                if self.dialect == Dialect.POSTGRES:
                    u_nullable.append((f"({orig_g})", f"({rhs_g})"))
                else:
                    u_conds.append(self._null_safe_eq(f"({orig_g})", f"({rhs_g})", is_nullable=True))
            def _u_rows(sel: str, key_conds: Sequence[str] = ()) -> str:
                all_c = u_conds + list(key_conds)
                w_u = f" WHERE {' AND '.join(all_c)}" if all_c else ""
                return f"(SELECT {sel} FROM ({inner_u}) AS {u_alias}{w_u})"

            u_agg_sql = self._sql_backfill_agg_expr(orig_item, native_sum=native_sum)
            if self._is_sqlite_resolved_sum(orig_item) and not native_sum:
                u_agg_sql = self._sqlite_resolved_sum_sql(
                    u_agg_sql,
                    self._sqlite_sum_resolver_sql(
                        _u_rows(self._sqlite_sum_resolver_input(self._effective_agg_value_expr(orig_item, record_prefix=None)))
                    ),
                )

            def _u_sub(key_conds: List[str]) -> str:
                return _u_rows(u_agg_sql, key_conds)

            return self._pg_null_split_subquery(_u_sub, u_nullable) if u_nullable else _u_sub([])
        from_sql, q_ref = self._single_base_table_ref()
        conds: List[str] = []
        if self.view.where_clause:
            conds.append(f"({self._rewrite_expr_for_record(self.view.where_clause, q_ref)})")
        nullable_keys: List[Tuple[str, str]] = []
        for g_expr in self._effective_group_by_exprs:
            lhs_g = self._rewrite_expr_for_record(g_expr, q_ref)
            if record_prefix == self._backing_table_name():
                lhs_g = self._pg_cast_if_array_expr(lhs_g, g_expr, stored_col=self._group_col_alias(g_expr))
            rhs_g = _group_record_expr(g_expr)
            is_nn = self._is_simple_col_ref(g_expr) and self._col_def(g_expr).not_null
            if self.dialect == Dialect.POSTGRES and not is_nn:
                # IS NOT DISTINCT FROM cannot use an index: split on NULL.
                nullable_keys.append((f"({lhs_g})", f"({rhs_g})"))
                continue
            conds.append(
                self._null_safe_eq(
                    f"({lhs_g})",
                    f"({rhs_g})",
                    is_nullable=not is_nn,
                )
            )
        wm_pk = self._watermark_pk_column() if processed_only else None
        if wm_pk:
            # Same window as _build_native_group_recompute and the trigger
            # guards (a claimed but not yet advanced watermark, cursor NULL,
            # covers the whole claimed range).
            q_pk = self._quote_pk_range_col(wm_pk)
            view_lit = self.db_view_name.replace("'", "''")
            conds.append(
                f"NOT EXISTS (SELECT 1 FROM {self.watermark_catalog_table} "
                f"WHERE view_name = '{view_lit}' AND backfill_active = 1 "
                f"AND (backfill_cursor_pk IS NULL OR ({q_ref}.{q_pk} > backfill_cursor_pk AND {q_ref}.{q_pk} <= backfill_max_pk)))"
            )
        # PostgreSQL order-sensitive aggregates (opt-in only) accumulate in
        # sequential-scan (ctid) order whatever access path the group filter uses.
        def _rows(sel: str, key_conds: Sequence[str] = ()) -> str:
            all_c = conds + list(key_conds)
            where_part = f" WHERE {' AND '.join(all_c)}" if all_c else ""
            # Under MySQL/MariaDB READ COMMITTED with binlog_format=ROW, a scalar
            # recompute subquery inside UPDATE executes as a non-locking consistent
            # read against the statement's pre-lock read view unless LOCK IN SHARE
            # MODE forces a locking current read of committed base rows.
            lock_part = " LOCK IN SHARE MODE" if self.dialect == Dialect.MYSQL else ""
            return f"(SELECT {sel} FROM {from_sql}{where_part}{lock_part})"

        agg_sql = self._pgmy_scan_ordered_agg_sql(item, native_sum=native_sum)
        if self._is_sqlite_resolved_sum(item) and not native_sum:
            agg_sql = self._sqlite_resolved_sum_sql(
                agg_sql,
                self._sqlite_sum_resolver_sql(
                    _rows(self._sqlite_sum_resolver_input(self._effective_agg_value_expr(item, record_prefix=None)))
                ),
            )

        def _sub(key_conds: List[str]) -> str:
            return _rows(agg_sql, key_conds)

        return self._pg_null_split_subquery(_sub, nullable_keys) if nullable_keys else _sub([])

    def _group_match_predicate_tier1(self, target_table: str, record_prefix: str, *, aux: bool = False) -> str:
        """Match ``target_table``'s group key columns with ``record_prefix``'s
        group expressions. ``aux``: an auxiliary table, whose key columns keep
        the model's types (the backing table's take the bound ones)."""
        grp_exprs = self._effective_group_by_exprs
        if not grp_exprs:
            return f"{target_table}.__mv_global_id = 1"
        if self._pg_use_native_nnd_key():
            # Native UNIQUE NULLS NOT DISTINCT key columns: no canonical key text.
            return " AND ".join(
                self._pg_nnd_key_eq(
                    f"{target_table}.{self._q(self._group_col_alias(g))}",
                    self._pg_cast_if_array_expr(
                        self._rewrite_expr_for_record(g, record_prefix),
                        g,
                        stored_col=None if aux else self._group_col_alias(g),
                    ),
                )
                for g in grp_exprs
            )
        if self._has_nullable_group_col():
            rec_exprs = [self._rewrite_expr_for_record(g, record_prefix) for g in grp_exprs]
            return f"{target_table}.__mv_pk = ({self._canonical_group_pk_expr(rec_exprs, key_types=self._group_key_output_types())})"
        preds: List[str] = []
        for g_expr in grp_exprs:
            mv_col = self._q(self._group_col_alias(g_expr))
            rec_e = self._rewrite_expr_for_record(g_expr, record_prefix)
            preds.append(f"{target_table}.{mv_col} = {rec_e}")
        return " AND ".join(preds)

    def _distinct_match_predicate(self, aux_tbl: str, val_expr: str, record_prefix: str) -> str:
        grp_pred = self._group_match_predicate_tier1(aux_tbl, record_prefix, aux=True)
        return f"{grp_pred} AND {aux_tbl}.{self._q('__val')} = ({val_expr})"

    def _build_plus_delta_statements(
        self,
        mv_table: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
        record_prefix: str = "NEW",
    ) -> List[str]:
        stmts: List[str] = []
        acnt_map = self._sqlite_acnt_map()
        fold_conds: List[str] = []
        has_nullable_grp = self._has_nullable_group_col()
        pk_cols = self._tier1_pk_cols()
        from_dual = " FROM DUAL" if self.dialect == Dialect.MYSQL else ""
        work_items = self._working_select_items
        grp_exprs = self._effective_group_by_exprs

        for ekey, (aux_tbl, rep_item, _) in distinct_aux_tables.items():
            val_expr = self._effective_agg_value_expr(rep_item, record_prefix=record_prefix)
            ins_cols: List[str] = []
            ins_vals: List[str] = []
            if not grp_exprs:
                ins_cols.append("__mv_global_id")
                ins_vals.append("1")
            elif has_nullable_grp and not self._pg_use_native_nnd_key():
                ins_cols.append("__mv_pk")
                rec_exprs = [self._rewrite_expr_for_record(g, record_prefix) for g in grp_exprs]
                ins_vals.append(self._canonical_group_pk_expr(rec_exprs, key_types=self._group_key_output_types()))
            else:
                for g_expr in grp_exprs:
                    ins_cols.append(self._group_col_alias(g_expr))
                    ins_vals.append(self._rewrite_expr_for_record(g_expr, record_prefix))
            ins_cols.extend(["__val", "__ref_cnt"])
            ins_vals.extend([val_expr, "1"])
            if self.dialect == Dialect.MYSQL:
                stmts.append(
                    f"INSERT INTO {aux_tbl} ({', '.join(self._q(c) for c in ins_cols)})\n"
                    f"    SELECT {', '.join(ins_vals)}{from_dual}\n"
                    f"    WHERE ({val_expr}) IS NOT NULL\n"
                    f"    ON DUPLICATE KEY UPDATE {self._q('__ref_cnt')} = {self._q('__ref_cnt')} + 1;"
                )
            else:
                q_aux_conflict = [self._q(c) for c in [*pk_cols, "__val"]]
                stmts.append(
                    f"INSERT INTO {aux_tbl} ({', '.join(self._q(c) for c in ins_cols)})\n"
                    f"    SELECT {', '.join(ins_vals)}\n"
                    f"    WHERE ({val_expr}) IS NOT NULL\n"
                    f"    ON CONFLICT ({', '.join(q_aux_conflict)}) DO UPDATE SET\n"
                    f"        {self._q('__ref_cnt')} = {aux_tbl}.{self._q('__ref_cnt')} + 1;"
                )

        def _is_newly_distinct_cond(item: SelectItem) -> str:
            ekey = expr_key_fn(item)
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            if not item.is_distinct:
                return f"({val_e}) IS NOT NULL"
            aux_tbl = distinct_aux_tables[ekey][0]
            match_p = self._distinct_match_predicate(aux_tbl, val_e, record_prefix)
            return f"({val_e}) IS NOT NULL AND (SELECT {aux_tbl}.{self._q('__ref_cnt')} FROM {aux_tbl} WHERE {match_p}) = 1"

        def _plus_inc_expr(item: SelectItem) -> str:
            return f"(CASE WHEN {_is_newly_distinct_cond(item)} THEN 1 ELSE 0 END)"

        def _plus_sum_expr(item: SelectItem, col_alias: str) -> str:
            raw = _plus_sum_expr_raw(item, col_alias)
            ekey = expr_key_fn(item)
            if ekey in acnt_map or self._sqlite_strict_integer_aggregate_arg(item):
                return self._sqlite_guarded_fold(
                    mv_table, col_alias, acnt_map.get(ekey), raw,
                    self._effective_agg_value_expr(item, record_prefix=record_prefix), fold_conds,
                    sumpn_cols=self._sqlite_sumpn_map().get(ekey),
                    is_plus=True,
                )
            return raw

        def _plus_sum_expr_raw(item: SelectItem, col_alias: str) -> str:
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            q_col = self._q(col_alias)
            if item.is_distinct:
                cond = _is_newly_distinct_cond(item)
                return (
                    f"(CASE WHEN NOT ({cond}) THEN {mv_table}.{q_col} "
                    f"WHEN {mv_table}.{q_col} IS NULL THEN ({val_e}) "
                    f"ELSE {mv_table}.{q_col} + ({val_e}) END)"
                )
            return (
                f"(CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{q_col} "
                f"WHEN {mv_table}.{q_col} IS NULL THEN ({val_e}) "
                f"ELSE {mv_table}.{q_col} + ({val_e}) END)"
            )

        def _plus_sum2_expr(item: SelectItem, col_alias: str) -> str:
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            q_col = self._q(col_alias)
            if self.dialect == Dialect.SQLITE:
                ekey = expr_key_fn(item)
                cnt_c = self._q(col_nonnull_count_map[ekey])
                sum_c = self._q(col_sum_map[ekey])
                delta = f"((1.0 * ({val_e})) - ((1.0 * {mv_table}.{sum_c}) / {mv_table}.{cnt_c}))"
                return (
                    f"(CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{q_col} "
                    f"WHEN {mv_table}.{cnt_c} <= 0 OR {mv_table}.{sum_c} IS NULL THEN 0.0 "
                    f"ELSE COALESCE({mv_table}.{q_col}, 0.0) + ({delta} * {delta} * ((1.0 * {mv_table}.{cnt_c}) / ({mv_table}.{cnt_c} + 1))) END)"
                )
            sq = self._var_sq_sql(val_e)
            return (
                f"(CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{q_col} "
                f"WHEN {mv_table}.{q_col} IS NULL THEN {sq} "
                f"ELSE {mv_table}.{q_col} + {sq} END)"
            )

        def _plus_tcnt_expr(item: SelectItem) -> str:
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            if self.dialect in (Dialect.POSTGRES, Dialect.SQLITE):
                # SQLite: plain truthiness (numeric coercion), the same predicate the
                # initial population uses; ``!= 0`` would make non-numeric TEXT true.
                return f"(CASE WHEN ({val_e}) IS NOT NULL AND ({val_e}) THEN 1 ELSE 0 END)"
            return f"(CASE WHEN ({val_e}) IS NOT NULL AND ({val_e}) != 0 THEN 1 ELSE 0 END)"

        insert_cols: List[str] = []
        insert_vals: List[str] = []
        update_assignments: List[str] = []
        updated_cols: Set[str] = set()

        if not grp_exprs:
            insert_cols.append("__mv_global_id")
            insert_vals.append("1")
        elif has_nullable_grp and not self._pg_use_native_nnd_key():
            insert_cols.append("__mv_pk")
            rec_exprs = [self._rewrite_expr_for_record(g, record_prefix) for g in grp_exprs]
            insert_vals.append(self._canonical_group_pk_expr(rec_exprs, key_types=self._group_key_output_types()))

        non_agg_aliases_lower = {
            item.alias.lower() for item in work_items if not item.is_aggregate
        }
        seen_hidden: Set[str] = set()
        for g_expr in grp_exprs:
            mv_col = self._group_col_alias(g_expr)
            if mv_col.lower() not in non_agg_aliases_lower and mv_col.lower() not in seen_hidden:
                seen_hidden.add(mv_col.lower())
                insert_cols.append(mv_col)
                insert_vals.append(self._rewrite_expr_for_record(g_expr, record_prefix))

        for item in work_items:
            if self._is_reader_derived_avg_item(item):
                continue
            col_alias = self._q(item.alias)
            insert_cols.append(col_alias)
            if not item.is_aggregate:
                insert_vals.append(self._rewrite_expr_for_record(item.raw_expr, record_prefix))
                continue

            updated_cols.add(col_alias)
            ekey = expr_key_fn(item)
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)

            if item.agg_func == AggFunc.COUNT_STAR and not item.filter_where:
                insert_vals.append("1")
            elif item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL):
                insert_vals.append(f"(CASE WHEN ({val_e}) IS NOT NULL THEN 1 ELSE 0 END)")
            elif self._sqlite_union_native_sum(item):
                insert_vals.append(self._build_recompute_subquery_raw(item, record_prefix, processed_only=True))
            elif (
                self._sqlite_exact_sum_enabled()
                and item.is_distinct
                and item.agg_func in (AggFunc.TOTAL, AggFunc.AVG)
            ):
                # The new group holds exactly the rows the triggers have folded;
                # the native aggregate applies SQLite's numeric conversion of
                # TEXT/BLOB inputs that a raw copy of the value would skip.
                insert_vals.append(
                    self._build_native_group_recompute(
                        self._sql_backfill_agg_expr(item), record_prefix, processed_only=True
                    )
                )
            elif item.agg_func == AggFunc.SUM:
                insert_vals.append(f"({val_e})")
            elif item.agg_func == AggFunc.TOTAL:
                insert_vals.append(f"(CASE WHEN ({val_e}) IS NULL THEN 0.0 ELSE 1.0 * ({val_e}) END)")
            elif item.agg_func == AggFunc.AVG:
                if self.dialect in (Dialect.POSTGRES, Dialect.MYSQL) and self._avg_native_sum_scale(item) is not None:
                    # A new group holds exactly this row: AVG = value / 1 with
                    # the native result scale (PostgreSQL numeric_div scale).
                    first = self._avg_from_sum_count_sql(item, f"({val_e})", "1")
                    insert_vals.append(f"(CASE WHEN ({val_e}) IS NULL THEN NULL ELSE {first} END)")
                elif self.dialect == Dialect.POSTGRES:
                    # One-row native AVG: keeps PostgreSQL's result type and
                    # numeric scale (AVG(int) of 50 is 50.0000000000000000,
                    # not the 50.0 of 1.0 * 50).
                    insert_vals.append(f"(CASE WHEN ({val_e}) IS NULL THEN NULL ELSE (SELECT AVG({val_e})) END)")
                else:
                    insert_vals.append(f"(CASE WHEN ({val_e}) IS NULL THEN NULL ELSE 1.0 * ({val_e}) END)")
            elif item.agg_func in (AggFunc.VAR_POP, AggFunc.STDDEV_POP):
                # A one-row population statistic is zero for finite values (NULL
                # for NULL or +/-Inf). PostgreSQL's NUMERIC variants return it
                # with scale 0 (`0`, not `0.0`); keep the native representation,
                # which is observable as text.
                if self.dialect == Dialect.SQLITE:
                    insert_vals.append(
                        f"(CASE WHEN ({val_e}) IS NULL "
                        f"OR (typeof({val_e}) <> 'integer' AND ((1.0 * ({val_e})) - (1.0 * ({val_e}))) IS NULL) "
                        f"THEN NULL ELSE 0.0 END)"
                    )
                else:
                    zero = (
                        "0"
                        if self.dialect == Dialect.POSTGRES
                        and self._statistical_result_storage_type(item) == "NUMERIC"
                        else "0.0"
                    )
                    insert_vals.append(f"(CASE WHEN ({val_e}) IS NULL THEN NULL ELSE {zero} END)")
            elif item.agg_func in (AggFunc.VAR_SAMP, AggFunc.STDDEV_SAMP):
                insert_vals.append("NULL")
            elif item.agg_func in (AggFunc.BIT_AND, AggFunc.BIT_OR, AggFunc.BIT_XOR) and self.dialect == Dialect.MYSQL:
                # MySQL bit aggregates are unsigned 64-bit: a one-row BIT_AND(-3)
                # is 18446744073709551613, and a raw negative value is out of
                # range for the BIGINT UNSIGNED column.
                insert_vals.append(f"CAST(({val_e}) AS UNSIGNED)")
            elif item.agg_func in (AggFunc.MIN, AggFunc.MAX, AggFunc.BIT_AND, AggFunc.BIT_OR, AggFunc.BIT_XOR):
                insert_vals.append(f"({val_e})")
            elif item.agg_func in (AggFunc.BOOL_AND, AggFunc.BOOL_OR):
                if self.dialect in (Dialect.POSTGRES, Dialect.SQLITE):
                    t_l, f_l = ("TRUE", "FALSE") if self.dialect == Dialect.POSTGRES else ("1", "0")
                    insert_vals.append(
                        f"(CASE WHEN ({val_e}) IS NULL THEN NULL WHEN ({val_e}) THEN {t_l} ELSE {f_l} END)"
                    )
                else:
                    insert_vals.append(
                        f"(CASE WHEN ({val_e}) IS NULL THEN NULL WHEN ({val_e}) != 0 THEN 1 ELSE 0 END)"
                    )
            else:
                insert_vals.append(f"({val_e})")

            if self._pgmy_native_recompute_item(item):
                # Recomputed natively by a separate statement once this
                # statement holds the group-row lock (never folded). MySQL and
                # MariaDB keep an unassigned column, so a self-assignment would
                # only grow every row trigger's body.
                if self.dialect != Dialect.MYSQL:
                    update_assignments.append(f"{col_alias} = {mv_table}.{col_alias}")
            elif item.agg_func == AggFunc.COUNT_STAR and not item.filter_where:
                update_assignments.append(f"{col_alias} = {mv_table}.{col_alias} + 1")
            elif item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL):
                update_assignments.append(
                    f"{col_alias} = {mv_table}.{col_alias} + {_plus_inc_expr(item)}"
                )
            elif self._sqlite_union_native_sum(item):
                update_assignments.append(
                    f"{col_alias} = {self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)}"
                )
            elif item.agg_func == AggFunc.SUM:
                new_sum = _plus_sum_expr(item, col_alias)
                update_assignments.append(f"{col_alias} = {new_sum}")
            elif item.agg_func == AggFunc.TOTAL:
                if item.is_distinct:
                    cond = _is_newly_distinct_cond(item)
                    inc_val = f"(CASE WHEN ({cond}) THEN 1.0 * ({val_e}) ELSE 0.0 END)"
                else:
                    inc_val = f"(CASE WHEN ({val_e}) IS NULL THEN 0.0 ELSE 1.0 * ({val_e}) END)"
                folded = f"{mv_table}.{col_alias} + {inc_val}"
                if self._sqlite_folds_aggregate(item) and (
                    ekey in acnt_map or self._sqlite_strict_integer_aggregate_arg(item)
                ):
                    folded = self._sqlite_guarded_fold(
                        mv_table, item.alias, acnt_map.get(ekey), folded, val_e, fold_conds,
                    )
                elif self._sqlite_exact_sum_enabled() and item.is_distinct:
                    folded = self._build_native_group_recompute(
                        self._sql_backfill_agg_expr(item), record_prefix, processed_only=True
                    )
                update_assignments.append(f"{col_alias} = {folded}")
            elif item.agg_func == AggFunc.AVG:
                if self._requires_native_avg_recompute(item):
                    recomputed = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                    update_assignments.append(f"{col_alias} = {recomputed}")
                elif self._sqlite_exact_sum_enabled() and item.is_distinct:
                    recomputed = self._build_native_group_recompute(
                        self._sql_backfill_agg_expr(item), record_prefix, processed_only=True
                    )
                    update_assignments.append(f"{col_alias} = {recomputed}")
                else:
                    cnt_col = self._q(col_nonnull_count_map[ekey])
                    sum_col = self._q(col_sum_map[ekey])
                    new_cnt = f"({mv_table}.{cnt_col} + {_plus_inc_expr(item)})"
                    new_sum = _plus_sum_expr(item, sum_col)
                    derived = self._avg_from_sum_count_sql(item, new_sum, new_cnt)
                    update_assignments.append(
                        f"{col_alias} = CASE WHEN {new_cnt} = 0 THEN NULL "
                        f"ELSE {derived} END"
                    )
            elif item.agg_func in (
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                # Backfill uses the engine's native statistical aggregate.
                # A Welford/raw-moment delta update uses a different floating
                # operation order and is not bit-identical for approximate
                # inputs. Re-evaluate the affected group with the same native
                # aggregate so the materialized result matches the live view.
                recomputed = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(f"{col_alias} = {recomputed}")
            elif item.agg_func == AggFunc.MIN:
                update_assignments.append(
                    f"{col_alias} = CASE "
                    f"WHEN ({val_e}) IS NULL THEN {mv_table}.{col_alias} "
                    f"WHEN {mv_table}.{col_alias} IS NULL OR ({val_e}) < {mv_table}.{col_alias} "
                    f"THEN ({val_e}) ELSE {mv_table}.{col_alias} END"
                )
            elif item.agg_func == AggFunc.MAX:
                update_assignments.append(
                    f"{col_alias} = CASE "
                    f"WHEN ({val_e}) IS NULL THEN {mv_table}.{col_alias} "
                    f"WHEN {mv_table}.{col_alias} IS NULL OR ({val_e}) > {mv_table}.{col_alias} "
                    f"THEN ({val_e}) ELSE {mv_table}.{col_alias} END"
                )
            elif item.agg_func == AggFunc.BIT_AND:
                update_assignments.append(
                    f"{col_alias} = CASE "
                    f"WHEN ({val_e}) IS NULL THEN {mv_table}.{col_alias} "
                    f"WHEN {mv_table}.{col_alias} IS NULL THEN ({val_e}) "
                    f"ELSE ({mv_table}.{col_alias} & ({val_e})) END"
                )
            elif item.agg_func == AggFunc.BIT_OR:
                update_assignments.append(
                    f"{col_alias} = CASE "
                    f"WHEN ({val_e}) IS NULL THEN {mv_table}.{col_alias} "
                    f"WHEN {mv_table}.{col_alias} IS NULL THEN ({val_e}) "
                    f"ELSE ({mv_table}.{col_alias} | ({val_e})) END"
                )
            elif item.agg_func == AggFunc.BIT_XOR:
                xor_expr = self._bitwise_xor_sql(f"{mv_table}.{col_alias}", f"({val_e})")
                update_assignments.append(
                    f"{col_alias} = CASE "
                    f"WHEN ({val_e}) IS NULL THEN {mv_table}.{col_alias} "
                    f"WHEN {mv_table}.{col_alias} IS NULL THEN ({val_e}) "
                    f"ELSE {xor_expr} END"
                )
            elif item.agg_func == AggFunc.BOOL_AND:
                cnt_col = self._q(col_nonnull_count_map[ekey])
                tcnt_col = self._q(col_true_cnt_map[ekey])
                new_cnt = f"({mv_table}.{cnt_col} + {_plus_inc_expr(item)})"
                new_tcnt = f"({mv_table}.{tcnt_col} + {_plus_tcnt_expr(item)})"
                t_lit = "TRUE" if self.dialect == Dialect.POSTGRES else "1"
                f_lit = "FALSE" if self.dialect == Dialect.POSTGRES else "0"
                update_assignments.append(
                    f"{col_alias} = CASE WHEN {new_cnt} = 0 THEN NULL "
                    f"WHEN {new_cnt} = {new_tcnt} THEN {t_lit} ELSE {f_lit} END"
                )
            elif item.agg_func == AggFunc.BOOL_OR:
                cnt_col = self._q(col_nonnull_count_map[ekey])
                tcnt_col = self._q(col_true_cnt_map[ekey])
                new_cnt = f"({mv_table}.{cnt_col} + {_plus_inc_expr(item)})"
                new_tcnt = f"({mv_table}.{tcnt_col} + {_plus_tcnt_expr(item)})"
                t_lit = "TRUE" if self.dialect == Dialect.POSTGRES else "1"
                f_lit = "FALSE" if self.dialect == Dialect.POSTGRES else "0"
                update_assignments.append(
                    f"{col_alias} = CASE WHEN {new_cnt} = 0 THEN NULL "
                    f"WHEN {new_tcnt} > 0 THEN {t_lit} ELSE {f_lit} END"
                )
            else:
                recomp = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(f"{col_alias} = {recomp}")

        q_row_count_col = self._q(row_count_col)
        if q_row_count_col not in updated_cols:
            insert_cols.append(q_row_count_col)
            insert_vals.append("1")
            update_assignments.append(f"{q_row_count_col} = {mv_table}.{q_row_count_col} + 1")
            updated_cols.add(q_row_count_col)

        ekey_to_item: Dict[str, SelectItem] = {
            expr_key_fn(it): it for it in work_items if it.is_aggregate
        }
        already_in_ins = set(insert_cols)
        for ekey, cnt_col in col_nonnull_count_map.items():
            it = ekey_to_item[ekey]
            q_cnt_col = self._q(cnt_col)
            val_e = self._effective_agg_value_expr(it, record_prefix=record_prefix)
            if q_cnt_col not in already_in_ins:
                insert_cols.append(q_cnt_col)
                insert_vals.append(f"(CASE WHEN ({val_e}) IS NOT NULL THEN 1 ELSE 0 END)")
                already_in_ins.add(q_cnt_col)
            if q_cnt_col not in updated_cols:
                update_assignments.append(
                    f"{q_cnt_col} = {mv_table}.{q_cnt_col} + {_plus_inc_expr(it)}"
                )
                updated_cols.add(q_cnt_col)

        for ekey, sum_col in col_sum_map.items():
            it = ekey_to_item[ekey]
            q_sum_col = self._q(sum_col)
            val_e = self._effective_agg_value_expr(it, record_prefix=record_prefix)
            if q_sum_col not in already_in_ins:
                insert_cols.append(q_sum_col)
                insert_vals.append(f"({val_e})")
                already_in_ins.add(q_sum_col)
            if q_sum_col not in updated_cols:
                update_assignments.append(f"{q_sum_col} = {_plus_sum_expr(it, q_sum_col)}")
                updated_cols.add(q_sum_col)

        for ekey, sum2_col in col_sum2_map.items():
            it = ekey_to_item[ekey]
            q_sum2_col = self._q(sum2_col)
            val_e = self._effective_agg_value_expr(it, record_prefix=record_prefix)
            if q_sum2_col not in already_in_ins:
                insert_cols.append(q_sum2_col)
                init_s2 = "0.0" if self.dialect == Dialect.SQLITE else self._var_sq_sql(val_e)
                insert_vals.append(
                    f"(CASE WHEN ({val_e}) IS NULL THEN NULL ELSE {init_s2} END)"
                )
                already_in_ins.add(q_sum2_col)
            if q_sum2_col not in updated_cols:
                update_assignments.append(f"{q_sum2_col} = {_plus_sum2_expr(it, q_sum2_col)}")
                updated_cols.add(q_sum2_col)

        for ekey, acnt_col in acnt_map.items():
            it = ekey_to_item[ekey]
            q_acnt = self._q(acnt_col)
            approx_e = self._sqlite_is_approx_value_sql(
                self._effective_agg_value_expr(it, record_prefix=record_prefix)
            )
            insert_cols.append(q_acnt)
            insert_vals.append(approx_e)
            already_in_ins.add(q_acnt)
            update_assignments.append(f"{q_acnt} = {mv_table}.{q_acnt} + {approx_e}")
            updated_cols.add(q_acnt)
        for ekey, (sumpos_col, sumneg_col) in self._sqlite_sumpn_map().items():
            it = ekey_to_item[ekey]
            val_e = self._effective_agg_value_expr(it, record_prefix=record_prefix)
            for col_name, term, is_pos in (
                (sumpos_col, self._sqlite_pos_term_sql(val_e), True),
                (sumneg_col, self._sqlite_neg_term_sql(val_e), False),
            ):
                q_sp = self._q(col_name)
                insert_cols.append(q_sp)
                insert_vals.append(term)
                already_in_ins.add(q_sp)
                inc = self._sqlite_sat_inc_val_sql(f"{mv_table}.{q_sp}", val_e, positive=is_pos)
                if it.is_distinct:
                    # The bounds of a DISTINCT SUM cover the group's distinct values only.
                    inc = f"(CASE WHEN {_is_newly_distinct_cond(it)} THEN {inc} ELSE {mv_table}.{q_sp} END)"
                update_assignments.append(f"{q_sp} = {inc}")
                updated_cols.add(q_sp)
        if self._sqlite_dirty_needed():
            q_dirty = self._q(self._SQLITE_DIRTY_COL)
            if acnt_map:
                # A new group row holds one value: exact for an integer (or NULL),
                # recomputed natively otherwise (e.g. SUM(-0.0) is 0.0 natively).
                approx_any = " OR ".join(
                    f"{self._sqlite_is_approx_value_sql(self._effective_agg_value_expr(ekey_to_item[k], record_prefix=record_prefix))} = 1"
                    for k in acnt_map
                )
                insert_cols.append(q_dirty)
                insert_vals.append(f"(CASE WHEN {approx_any} THEN 1 ELSE 0 END)")
                already_in_ins.add(q_dirty)
            update_assignments.append(self._sqlite_dirty_fold_assignment(mv_table, fold_conds))
            updated_cols.add(q_dirty)

        for ekey, tcnt_col in col_true_cnt_map.items():
            it = ekey_to_item[ekey]
            q_tcnt_col = self._q(tcnt_col)
            if q_tcnt_col not in already_in_ins:
                insert_cols.append(q_tcnt_col)
                insert_vals.append(_plus_tcnt_expr(it))
                already_in_ins.add(q_tcnt_col)
            if q_tcnt_col not in updated_cols:
                update_assignments.append(
                    f"{q_tcnt_col} = {mv_table}.{q_tcnt_col} + {_plus_tcnt_expr(it)}"
                )
                updated_cols.add(q_tcnt_col)

        # In MySQL, ON DUPLICATE KEY UPDATE evaluates left-to-right, so derived columns must come first
        derived_aliases = {
            self._q(it.alias)
            for it in work_items
            if it.is_aggregate
            and it.agg_func
            in (
                AggFunc.AVG,
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
                AggFunc.BOOL_AND,
                AggFunc.BOOL_OR,
            )
        }
        ordered_updates = [
            a for a in update_assignments if a.split("=")[0].strip() in derived_aliases
        ] + [
            a for a in update_assignments if a.split("=")[0].strip() not in derived_aliases
        ]

        q_insert_cols = [self._q(c) for c in insert_cols]
        q_pk_cols = [self._q(c) for c in pk_cols]
        if self.dialect == Dialect.MYSQL:
            stmts.append(
                f"INSERT INTO {mv_table} ({', '.join(q_insert_cols)})\n"
                f"    VALUES ({', '.join(insert_vals)})\n"
                f"    ON DUPLICATE KEY UPDATE\n"
                f"        {', '.join(ordered_updates)};"
            )
        else:
            stmts.append(
                f"INSERT INTO {mv_table} ({', '.join(q_insert_cols)})\n"
                f"    SELECT {', '.join(insert_vals)}\n"
                f"    WHERE TRUE\n"
                f"    ON CONFLICT ({', '.join(q_pk_cols)}) DO UPDATE SET\n"
                f"        {', '.join(ordered_updates)};"
            )
        return stmts

    def _build_minus_delta_statements(
        self,
        mv_table: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
        record_prefix: str = "OLD",
        include_delete_zero_mv: bool = True,
    ) -> Tuple[List[str], Optional[str]]:
        stmts: List[str] = []
        acnt_map = self._sqlite_acnt_map()
        fold_conds: List[str] = []
        work_items = self._working_select_items
        grp_exprs = self._effective_group_by_exprs

        for ekey, (aux_tbl, rep_item, _) in distinct_aux_tables.items():
            val_expr = self._effective_agg_value_expr(rep_item, record_prefix=record_prefix)
            match_p = self._distinct_match_predicate(aux_tbl, val_expr, record_prefix)
            stmts.append(
                f"UPDATE {aux_tbl}\n"
                f"    SET {self._q('__ref_cnt')} = {aux_tbl}.{self._q('__ref_cnt')} - 1\n"
                f"    WHERE ({val_expr}) IS NOT NULL AND {match_p};"
            )

        def _is_last_distinct_cond(item: SelectItem) -> str:
            ekey = expr_key_fn(item)
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            if not item.is_distinct:
                return f"({val_e}) IS NOT NULL"
            aux_tbl = distinct_aux_tables[ekey][0]
            match_p = self._distinct_match_predicate(aux_tbl, val_e, record_prefix)
            return f"({val_e}) IS NOT NULL AND (SELECT {aux_tbl}.{self._q('__ref_cnt')} FROM {aux_tbl} WHERE {match_p}) <= 0"

        def _minus_dec_expr(item: SelectItem) -> str:
            return f"(CASE WHEN {_is_last_distinct_cond(item)} THEN 1 ELSE 0 END)"

        def _minus_sum_expr(item: SelectItem, col_alias: str, cnt_col: str) -> str:
            raw = _minus_sum_expr_raw(item, col_alias, cnt_col)
            ekey = expr_key_fn(item)
            if ekey in acnt_map or self._sqlite_strict_integer_aggregate_arg(item):
                return self._sqlite_guarded_fold(
                    mv_table, col_alias, acnt_map.get(ekey), raw,
                    self._effective_agg_value_expr(item, record_prefix=record_prefix), fold_conds,
                    sumpn_cols=self._sqlite_sumpn_map().get(ekey),
                    is_plus=False,
                )
            return raw

        def _minus_sum_expr_raw(item: SelectItem, col_alias: str, cnt_col: str) -> str:
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            q_col = self._q(col_alias)
            q_cnt = self._q(cnt_col)
            new_cnt = f"({mv_table}.{q_cnt} - {_minus_dec_expr(item)})"
            if item.is_distinct:
                cond = _is_last_distinct_cond(item)
                return (
                    f"(CASE WHEN NOT ({cond}) THEN {mv_table}.{q_col} "
                    f"WHEN {new_cnt} <= 0 THEN NULL "
                    f"ELSE {mv_table}.{q_col} - ({val_e}) END)"
                )
            return (
                f"(CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{q_col} "
                f"WHEN {new_cnt} <= 0 THEN NULL "
                f"ELSE {mv_table}.{q_col} - ({val_e}) END)"
            )

        def _minus_sum2_expr(item: SelectItem, col_alias: str, cnt_col: str) -> str:
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            q_col = self._q(col_alias)
            q_cnt = self._q(cnt_col)
            new_cnt = f"({mv_table}.{q_cnt} - {_minus_dec_expr(item)})"
            if self.dialect == Dialect.SQLITE:
                ekey = expr_key_fn(item)
                sum_c = self._q(col_sum_map[ekey])
                delta = f"((1.0 * ({val_e})) - ((1.0 * {mv_table}.{sum_c}) / {mv_table}.{q_cnt}))"
                return (
                    f"(CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{q_col} "
                    f"WHEN {new_cnt} <= 0 THEN NULL "
                    f"WHEN {new_cnt} = 1 THEN 0.0 "
                    f"ELSE MAX(0.0, COALESCE({mv_table}.{q_col}, 0.0) - ({delta} * {delta} * ((1.0 * {mv_table}.{q_cnt}) / ({mv_table}.{q_cnt} - 1)))) END)"
                )
            sq = self._var_sq_sql(val_e)
            return (
                f"(CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{q_col} "
                f"WHEN {new_cnt} <= 0 THEN NULL "
                f"ELSE {mv_table}.{q_col} - {sq} END)"
            )

        def _minus_tcnt_expr(item: SelectItem) -> str:
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)
            if self.dialect in (Dialect.POSTGRES, Dialect.SQLITE):
                # SQLite: plain truthiness (numeric coercion), the same predicate the
                # initial population uses; ``!= 0`` would make non-numeric TEXT true.
                return f"(CASE WHEN ({val_e}) IS NOT NULL AND ({val_e}) THEN 1 ELSE 0 END)"
            return f"(CASE WHEN ({val_e}) IS NOT NULL AND ({val_e}) != 0 THEN 1 ELSE 0 END)"

        update_assignments: List[str] = []
        updated_cols: Set[str] = set()

        for item in work_items:
            if not item.is_aggregate or self._is_reader_derived_avg_item(item):
                continue
            col_alias = self._q(item.alias)
            updated_cols.add(col_alias)
            ekey = expr_key_fn(item)
            val_e = self._effective_agg_value_expr(item, record_prefix=record_prefix)

            if self._pgmy_native_recompute_item(item):
                # Recomputed after the group-row lock (see the plus delta).
                if self.dialect != Dialect.MYSQL:
                    update_assignments.append(f"{col_alias} = {mv_table}.{col_alias}")
            elif item.agg_func == AggFunc.COUNT_STAR and not item.filter_where:
                update_assignments.append(f"{col_alias} = {mv_table}.{col_alias} - 1")
            elif item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL):
                update_assignments.append(
                    f"{col_alias} = {mv_table}.{col_alias} - {_minus_dec_expr(item)}"
                )
            elif self._sqlite_union_native_sum(item):
                update_assignments.append(
                    f"{col_alias} = {self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)}"
                )
            elif item.agg_func == AggFunc.SUM:
                cnt_col = self._q(col_nonnull_count_map[ekey])
                update_assignments.append(
                    f"{col_alias} = {_minus_sum_expr(item, col_alias, cnt_col)}"
                )
            elif item.agg_func == AggFunc.TOTAL:
                if item.is_distinct:
                    cond = _is_last_distinct_cond(item)
                    dec_val = f"(CASE WHEN ({cond}) THEN 1.0 * ({val_e}) ELSE 0.0 END)"
                else:
                    dec_val = f"(CASE WHEN ({val_e}) IS NULL THEN 0.0 ELSE 1.0 * ({val_e}) END)"
                folded = f"{mv_table}.{col_alias} - {dec_val}"
                if self._sqlite_folds_aggregate(item) and (
                    ekey in acnt_map or self._sqlite_strict_integer_aggregate_arg(item)
                ):
                    folded = self._sqlite_guarded_fold(
                        mv_table, item.alias, acnt_map.get(ekey), folded, val_e, fold_conds,
                    )
                elif self._sqlite_exact_sum_enabled() and item.is_distinct:
                    folded = self._build_native_group_recompute(
                        self._sql_backfill_agg_expr(item), record_prefix, processed_only=True
                    )
                update_assignments.append(f"{col_alias} = {folded}")
            elif item.agg_func == AggFunc.AVG:
                if self._requires_native_avg_recompute(item):
                    recomputed = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                    update_assignments.append(f"{col_alias} = {recomputed}")
                elif self._sqlite_exact_sum_enabled() and item.is_distinct:
                    recomputed = self._build_native_group_recompute(
                        self._sql_backfill_agg_expr(item), record_prefix, processed_only=True
                    )
                    update_assignments.append(f"{col_alias} = {recomputed}")
                else:
                    cnt_col = self._q(col_nonnull_count_map[ekey])
                    sum_col = self._q(col_sum_map[ekey])
                    new_cnt = f"({mv_table}.{cnt_col} - {_minus_dec_expr(item)})"
                    new_sum = _minus_sum_expr(item, sum_col, cnt_col)
                    derived = self._avg_from_sum_count_sql(item, new_sum, new_cnt)
                    update_assignments.append(
                        f"{col_alias} = CASE WHEN {new_cnt} <= 0 THEN NULL "
                        f"ELSE {derived} END"
                    )
            elif item.agg_func in (
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                recomputed = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(f"{col_alias} = {recomputed}")
            elif item.agg_func == AggFunc.MIN:
                recomp = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(
                    f"{col_alias} = CASE WHEN ({val_e}) IS NOT NULL AND {mv_table}.{col_alias} >= ({val_e}) "
                    f"THEN {recomp} ELSE {mv_table}.{col_alias} END"
                )
            elif item.agg_func == AggFunc.MAX:
                recomp = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(
                    f"{col_alias} = CASE WHEN ({val_e}) IS NOT NULL AND {mv_table}.{col_alias} <= ({val_e}) "
                    f"THEN {recomp} ELSE {mv_table}.{col_alias} END"
                )
            elif item.agg_func in (AggFunc.BIT_AND, AggFunc.BIT_OR):
                recomp = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(
                    f"{col_alias} = CASE WHEN ({val_e}) IS NOT NULL "
                    f"THEN {recomp} ELSE {mv_table}.{col_alias} END"
                )
            elif item.agg_func == AggFunc.BIT_XOR:
                cnt_col = self._q(col_nonnull_count_map[ekey])
                new_cnt = f"({mv_table}.{cnt_col} - {_minus_dec_expr(item)})"
                xor_expr = self._bitwise_xor_sql(f"{mv_table}.{col_alias}", f"({val_e})")
                update_assignments.append(
                    f"{col_alias} = CASE WHEN ({val_e}) IS NULL THEN {mv_table}.{col_alias} "
                    f"WHEN {new_cnt} <= 0 THEN NULL ELSE {xor_expr} END"
                )
            elif item.agg_func == AggFunc.BOOL_AND:
                cnt_col = self._q(col_nonnull_count_map[ekey])
                tcnt_col = self._q(col_true_cnt_map[ekey])
                new_cnt = f"({mv_table}.{cnt_col} - {_minus_dec_expr(item)})"
                new_tcnt = f"({mv_table}.{tcnt_col} - {_minus_tcnt_expr(item)})"
                t_lit = "TRUE" if self.dialect == Dialect.POSTGRES else "1"
                f_lit = "FALSE" if self.dialect == Dialect.POSTGRES else "0"
                update_assignments.append(
                    f"{col_alias} = CASE WHEN {new_cnt} <= 0 THEN NULL "
                    f"WHEN {new_cnt} = {new_tcnt} THEN {t_lit} ELSE {f_lit} END"
                )
            elif item.agg_func == AggFunc.BOOL_OR:
                cnt_col = self._q(col_nonnull_count_map[ekey])
                tcnt_col = self._q(col_true_cnt_map[ekey])
                new_cnt = f"({mv_table}.{cnt_col} - {_minus_dec_expr(item)})"
                new_tcnt = f"({mv_table}.{tcnt_col} - {_minus_tcnt_expr(item)})"
                t_lit = "TRUE" if self.dialect == Dialect.POSTGRES else "1"
                f_lit = "FALSE" if self.dialect == Dialect.POSTGRES else "0"
                update_assignments.append(
                    f"{col_alias} = CASE WHEN {new_cnt} <= 0 THEN NULL "
                    f"WHEN {new_tcnt} > 0 THEN {t_lit} ELSE {f_lit} END"
                )
            else:
                recomp = self._build_recompute_subquery_raw(item, record_prefix, processed_only=True)
                update_assignments.append(f"{col_alias} = {recomp}")

        q_row_count_col = self._q(row_count_col)
        if q_row_count_col not in updated_cols:
            update_assignments.append(f"{q_row_count_col} = {mv_table}.{q_row_count_col} - 1")
            updated_cols.add(q_row_count_col)

        ekey_to_item: Dict[str, SelectItem] = {
            expr_key_fn(it): it for it in work_items if it.is_aggregate
        }
        for ekey, cnt_col in col_nonnull_count_map.items():
            q_cnt_col = self._q(cnt_col)
            if q_cnt_col not in updated_cols:
                it = ekey_to_item[ekey]
                update_assignments.append(
                    f"{q_cnt_col} = {mv_table}.{q_cnt_col} - {_minus_dec_expr(it)}"
                )
                updated_cols.add(q_cnt_col)

        for ekey, sum_col in col_sum_map.items():
            q_sum_col = self._q(sum_col)
            if q_sum_col not in updated_cols:
                it = ekey_to_item[ekey]
                cnt_col = self._q(col_nonnull_count_map[ekey])
                update_assignments.append(
                    f"{q_sum_col} = {_minus_sum_expr(it, q_sum_col, cnt_col)}"
                )
                updated_cols.add(q_sum_col)

        for ekey, sum2_col in col_sum2_map.items():
            q_sum2_col = self._q(sum2_col)
            if q_sum2_col not in updated_cols:
                it = ekey_to_item[ekey]
                cnt_col = self._q(col_nonnull_count_map[ekey])
                update_assignments.append(
                    f"{q_sum2_col} = {_minus_sum2_expr(it, q_sum2_col, cnt_col)}"
                )
                updated_cols.add(q_sum2_col)

        for ekey, acnt_col in acnt_map.items():
            it = ekey_to_item[ekey]
            q_acnt = self._q(acnt_col)
            approx_e = self._sqlite_is_approx_value_sql(
                self._effective_agg_value_expr(it, record_prefix=record_prefix)
            )
            update_assignments.append(f"{q_acnt} = {mv_table}.{q_acnt} - {approx_e}")
            updated_cols.add(q_acnt)
        for ekey, (sumpos_col, sumneg_col) in self._sqlite_sumpn_map().items():
            it = ekey_to_item[ekey]
            val_e = self._effective_agg_value_expr(it, record_prefix=record_prefix)
            for col_name, is_pos in ((sumpos_col, True), (sumneg_col, False)):
                q_sp = self._q(col_name)
                dec = self._sqlite_sat_dec_val_sql(f"{mv_table}.{q_sp}", val_e, positive=is_pos)
                if it.is_distinct:
                    # The bounds of a DISTINCT SUM cover the group's distinct values only.
                    dec = f"(CASE WHEN {_is_last_distinct_cond(it)} THEN {dec} ELSE {mv_table}.{q_sp} END)"
                update_assignments.append(f"{q_sp} = {dec}")
                updated_cols.add(q_sp)
        if self._sqlite_dirty_needed():
            update_assignments.append(self._sqlite_dirty_fold_assignment(mv_table, fold_conds))
            updated_cols.add(self._q(self._SQLITE_DIRTY_COL))

        for ekey, tcnt_col in col_true_cnt_map.items():
            q_tcnt_col = self._q(tcnt_col)
            if q_tcnt_col not in updated_cols:
                it = ekey_to_item[ekey]
                update_assignments.append(
                    f"{q_tcnt_col} = {mv_table}.{q_tcnt_col} - {_minus_tcnt_expr(it)}"
                )
                updated_cols.add(q_tcnt_col)

        # In MySQL, UPDATE evaluates SET assignments left-to-right!
        # Order: (1) derived aggs (AVG, VAR, STDDEV, BIT_XOR, BOOL_AND, BOOL_OR)
        #        (2) SUM / sum2 / true_cnt (which read col_nonnull_count_map)
        #        (3) counts & MIN/MAX
        high_priority_cols = (
            {
                self._q(it.alias)
                for it in work_items
                if it.is_aggregate
                and it.agg_func
                in (
                    AggFunc.AVG,
                    AggFunc.VAR_POP,
                    AggFunc.VAR_SAMP,
                    AggFunc.STDDEV_POP,
                    AggFunc.STDDEV_SAMP,
                    AggFunc.BIT_XOR,
                    AggFunc.BOOL_AND,
                    AggFunc.BOOL_OR,
                )
            }
        )
        mid_priority_cols = (
            {self._q(it.alias) for it in work_items if it.is_aggregate and it.agg_func == AggFunc.SUM}
            | {self._q(c) for c in col_sum_map.values()}
            | {self._q(c) for c in col_sum2_map.values()}
            | {self._q(c) for c in col_true_cnt_map.values()}
        )
        tier_1 = [a for a in update_assignments if a.split("=")[0].strip() in high_priority_cols]
        tier_2 = [
            a
            for a in update_assignments
            if a.split("=")[0].strip() not in high_priority_cols
            and a.split("=")[0].strip() in mid_priority_cols
        ]
        tier_3 = [
            a
            for a in update_assignments
            if a.split("=")[0].strip() not in high_priority_cols
            and a.split("=")[0].strip() not in mid_priority_cols
        ]
        ordered_updates = tier_1 + tier_2 + tier_3

        grp_pred = self._group_match_predicate_tier1(mv_table, record_prefix)
        stmts.append(
            f"UPDATE {mv_table}\n"
            f"    SET {', '.join(ordered_updates)}\n"
            f"    WHERE {grp_pred};"
        )

        for ekey, (aux_tbl, rep_item, _) in distinct_aux_tables.items():
            val_expr = self._effective_agg_value_expr(rep_item, record_prefix=record_prefix)
            match_p = self._distinct_match_predicate(aux_tbl, val_expr, record_prefix)
            stmts.append(
                f"DELETE FROM {aux_tbl}\n"
                f"    WHERE ({val_expr}) IS NOT NULL AND ({match_p}) AND {aux_tbl}.{self._q('__ref_cnt')} <= 0;"
            )

        delete_zero_mv_stmt: Optional[str] = None
        if grp_exprs:
            delete_zero_mv_stmt = (
                f"DELETE FROM {mv_table}\n"
                f"    WHERE ({grp_pred}) AND {mv_table}.{self._q(row_count_col)} <= 0;"
            )
            if include_delete_zero_mv:
                stmts.append(delete_zero_mv_stmt)

        return stmts, delete_zero_mv_stmt

    def _apply_where_guard_to_stmt(self, stmt: str, where_cond: Optional[str]) -> str:
        if not where_cond:
            return stmt
        s = stmt.strip()
        try:
            toks = _tokenize_sql(s, read=_sqlglot_dialect(self.dialect))
        except Exception:
            return stmt
        is_insert_into = (
            len(toks) >= 2
            and toks[0].token_type == SQLGlotTokenType.INSERT
            and toks[1].token_type == SQLGlotTokenType.INTO
        )
        is_update = len(toks) >= 1 and toks[0].token_type == SQLGlotTokenType.UPDATE
        is_delete_from = (
            len(toks) >= 2
            and toks[0].token_type == SQLGlotTokenType.DELETE
            and toks[1].token_type == SQLGlotTokenType.FROM
        )
        if is_insert_into or is_update or is_delete_from:
            depth = 0
            where_idx: Optional[int] = None
            for idx, tok in enumerate(toks):
                if tok.token_type == SQLGlotTokenType.L_PAREN:
                    depth += 1
                elif tok.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                    depth -= 1
                elif depth == 0 and tok.token_type == SQLGlotTokenType.WHERE:
                    where_idx = idx
                    break
            if where_idx is not None:
                if (
                    is_insert_into
                    and where_idx + 1 < len(toks)
                    and toks[where_idx + 1].token_type == SQLGlotTokenType.TRUE
                ):
                    t_true = toks[where_idx + 1]
                    return f"{s[:t_true.start]}({where_cond}){s[t_true.end + 1:]}"
                after_pos = toks[where_idx].end + 1
                return f"{s[:after_pos]} ({where_cond}) AND {s[after_pos:].lstrip()}"
            if self.dialect == Dialect.MYSQL:
                return f"IF ({where_cond}) THEN\n        {s}\n    END IF;"
        return stmt


    def _pg_single_table_aggregate_spec_and_source(
        self,
        mv_table: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
    ) -> Tuple[PgAggregateSpec, PgDeltaSource]:
        """Build the PostgreSQL ``(PgAggregateSpec, PgDeltaSource)`` for a single-table aggregate view."""
        rec = "__mv_d"
        work_items = list(self._working_select_items)
        grp_exprs = list(self._effective_group_by_exprs)
        ekey_to_item: Dict[str, SelectItem] = {}
        for it in work_items:
            if it.is_aggregate:
                ekey_to_item.setdefault(expr_key_fn(it), it)
        for ekey, (_tbl, rep_item, _dt) in distinct_aux_tables.items():
            ekey_to_item.setdefault(ekey, rep_item)
        values = {
            ekey: self._effective_agg_value_expr(it, record_prefix=rec) for ekey, it in ekey_to_item.items()
        }
        group_aliases = {self._group_col_alias(g).lower() for g in grp_exprs}
        extras = {
            it.alias.lower(): self._rewrite_expr_for_record(it.raw_expr, rec)
            for it in work_items
            if not it.is_aggregate and it.alias.lower() not in group_aliases
        }
        where = self._rewrite_expr_for_record(self.view.where_clause, rec) if self.view.where_clause else None
        wm_pk_col = self._watermark_pk_column()
        wm = self._pg_watermark_predicate(rec, wm_pk_col) if wm_pk_col else None
        if wm:
            where = f"({where}) AND ({wm})" if where else wm
        source = PgDeltaSource(
            from_sql=lambda signed: f"(\n        {signed}\n        ) AS {rec}",
            sign=f"{rec}.{SIGN}",
            where=where,
            keys=[self._rewrite_expr_for_record(g, rec) for g in grp_exprs],
            values=values,
            extras=extras,
        )
        # The PostgreSQL statement emitter treats sum_map entries as
        # algebraic state and requires a matching non-NULL counter. A native
        # recompute SUM is instead populated by the post-lock recompute
        # statement, so its visible output column must not be registered as
        # hidden sum state here.
        native_recompute_sum_keys = {
            expr_key_fn(item)
            for item in work_items
            if item.agg_func == AggFunc.SUM
            and not item.is_distinct
            and self._pgmy_native_recompute_item(item)
        }
        pg_sum_map = {
            ekey: sum_col for ekey, sum_col in col_sum_map.items()
            if ekey not in native_recompute_sum_keys
        }
        spec = PgAggregateSpec(
            mv_table=mv_table,
            row_count_col=row_count_col,
            items=work_items,
            grp_exprs=grp_exprs,
            has_nullable_grp=self._has_nullable_group_col(),
            pk_cols=self._tier1_pk_cols(),
            nonnull_map=col_nonnull_count_map,
            sum_map=pg_sum_map,
            sum2_map=col_sum2_map,
            tcnt_map=col_true_cnt_map,
            distinct_aux=distinct_aux_tables,
            value_key=expr_key_fn,
            recompute=lambda it: self._build_recompute_subquery_raw(it, mv_table, processed_only=True),
            # Order-sensitive aggregates (opt-in) are never folded: recomputed
            # natively in the statement after the lock statement.
            native_recompute=lambda it: (
                self._requires_native_avg_recompute(it) or self._pgmy_native_recompute_item(it)
            ),
            recompute_group_keys=lambda exprs: self._build_native_group_recompute(
                ", ".join(
                    f"{self._rewrite_expr_for_record(e, self._single_base_table_ref()[1])} AS __mv_l{idx}"
                    for idx, e in enumerate(exprs)
                ),
                mv_table,
                processed_only=True,
                limit_one=True,
            )[1:-1],
            native_nulls_not_distinct=self._pg_use_native_nnd_key(),
        )
        return spec, source

    def _pg_single_table_aggregate_bodies(
        self,
        mv_table: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
    ) -> Dict[str, str]:
        """PostgreSQL statement-level bodies of a single-table aggregate view."""
        spec, source = self._pg_single_table_aggregate_spec_and_source(
            mv_table=mv_table,
            row_count_col=row_count_col,
            col_nonnull_count_map=col_nonnull_count_map,
            col_sum_map=col_sum_map,
            col_sum2_map=col_sum2_map,
            col_true_cnt_map=col_true_cnt_map,
            distinct_aux_tables=distinct_aux_tables,
            expr_key_fn=expr_key_fn,
        )
        return self._pg_aggregate_bodies(spec, [source], base_t=self.view.base_table)

    def _build_same_group_update_plan(
        self,
        mv_table: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
        wm_pk_col: Optional[str],
        recompute_new: Optional[str],
    ) -> Tuple[Optional[str], Optional[List[str]]]:
        """Build a single-statement in-place UPDATE for same-group UPDATEs on
        SQLite and MySQL/MariaDB pure algebraic single-table grouped views.

        Avoids the 3-statement retract + upsert + empty-group delete sequence
        when a row stays in its existing group (e.g. ``UPDATE t SET v = v + 1``).
        """
        if (
            self.dialect not in (Dialect.SQLITE, Dialect.MYSQL)
            or self._alg_mode != "single"
            or not self._effective_group_by_exprs
            or distinct_aux_tables
            or self._pgmy_native_recompute_items()
        ):
            return None, None
        if self.dialect == Dialect.SQLITE and self.view.where_clause:
            return None, None

        work_items = self._working_select_items
        for it in work_items:
            if not it.is_aggregate:
                continue
            if it.is_distinct:
                return None, None
            if it.agg_func not in (
                AggFunc.COUNT_STAR,
                AggFunc.COUNT_COL,
                AggFunc.SUM,
                AggFunc.TOTAL,
                AggFunc.AVG,
            ):
                return None, None
            if it.agg_func == AggFunc.AVG and not self._is_reader_derived_avg_item(it):
                return None, None

        grp_exprs = self._effective_group_by_exprs
        same_cond_parts: List[str] = []
        seen_expr_low: Set[str] = set()
        for g_expr in grp_exprs:
            g_low = g_expr.strip().lower()
            if g_low in seen_expr_low:
                continue
            seen_expr_low.add(g_low)
            is_null = not (self._is_simple_col_ref(g_expr) and self._col_def(g_expr).not_null)
            same_cond_parts.append(
                self._identical_row_values_sql(
                    self._rewrite_expr_for_record(g_expr, "OLD"),
                    self._rewrite_expr_for_record(g_expr, "NEW"),
                    is_null,
                    expression=not self._is_simple_col_ref(g_expr),
                )
            )
        for it in work_items:
            if it.is_aggregate:
                continue
            r_low = it.raw_expr.strip().lower()
            if r_low in seen_expr_low:
                continue
            seen_expr_low.add(r_low)
            is_null = not (self._is_simple_col_ref(it.raw_expr) and self._col_def(it.raw_expr).not_null)
            same_cond_parts.append(
                self._identical_row_values_sql(
                    self._rewrite_expr_for_record(it.raw_expr, "OLD"),
                    self._rewrite_expr_for_record(it.raw_expr, "NEW"),
                    is_null,
                    expression=not self._is_simple_col_ref(it.raw_expr),
                )
            )
        if self.dialect == Dialect.SQLITE and wm_pk_col:
            q_wm_pk = self._quote_pk_range_col(wm_pk_col)
            same_cond_parts.append(f"OLD.{q_wm_pk} IS NEW.{q_wm_pk}")
        same_cond = " AND ".join(same_cond_parts)

        acnt_map = self._sqlite_acnt_map()
        sumpn_map = self._sqlite_sumpn_map()
        same_fold_conds: List[str] = []
        q_row_count = self._q(row_count_col)
        ekey_to_item: Dict[str, SelectItem] = {
            expr_key_fn(it): it for it in work_items if it.is_aggregate
        }

        def _is_not_null_unfiltered(item: SelectItem) -> bool:
            return bool(
                not item.filter_where
                and item.arg_expr
                and self._is_simple_col_ref(item.arg_expr)
                and self._col_def(item.arg_expr).not_null
            )

        def _same_sum_fold(
            item: SelectItem, col_alias: str, cnt_col: str, *, is_real_accum: bool
        ) -> str:
            q_col = self._q(col_alias)
            q_cnt = self._q(cnt_col)
            old_v = self._effective_agg_value_expr(item, record_prefix="OLD")
            new_v = self._effective_agg_value_expr(item, record_prefix="NEW")
            is_nn = _is_not_null_unfiltered(item)
            if is_nn:
                step1 = f"({mv_table}.{q_col} - ({old_v}))"
                raw_fold = f"({step1} + ({new_v}))"
            else:
                old_inc = f"(CASE WHEN ({old_v}) IS NOT NULL THEN 1 ELSE 0 END)"
                new_inc = f"(CASE WHEN ({new_v}) IS NOT NULL THEN 1 ELSE 0 END)"
                new_cnt = f"({mv_table}.{q_cnt} - {old_inc} + {new_inc})"
                step1 = f"(COALESCE({mv_table}.{q_col}, 0) - COALESCE(({old_v}), 0))"
                raw_fold = (
                    f"(CASE WHEN {new_cnt} <= 0 THEN NULL "
                    f"ELSE ({step1} + COALESCE(({new_v}), 0)) END)"
                )
            ekey = expr_key_fn(item)
            if ekey not in acnt_map and not self._sqlite_strict_integer_aggregate_arg(item):
                return raw_fold
            q_acnt = self._q(acnt_map[ekey]) if ekey in acnt_map else None
            counter_guard = f"{mv_table}.{q_acnt} = 0 AND " if q_acnt is not None else ""
            if is_real_accum:
                exact_c = (
                    f"({counter_guard}"
                    f"typeof({old_v}) IN ('integer', 'null') "
                    f"AND typeof({new_v}) IN ('integer', 'null') "
                    f"AND typeof({mv_table}.{q_col}) IN ('real', 'null') "
                    f"AND ABS(1.0 * COALESCE({mv_table}.{q_col}, 0)) "
                    f"+ ABS(1.0 * COALESCE({old_v}, 0)) "
                    f"+ ABS(1.0 * COALESCE({new_v}, 0)) < {self._SQLITE_EXACT_FLOAT_LIMIT}"
                    f"{self._sqlite_sum_raise_guard(mv_table, col_alias)})"
                )
            else:
                sumpn_guard = ""
                if ekey in sumpn_map and self._sqlite_sum_raise_col(col_alias) is not None:
                    pos_col, neg_col = sumpn_map[ekey]
                    p_safe, _ = self._sqlite_sat_replace_parts(
                        f"{mv_table}.{self._q(pos_col)}", old_v, new_v, positive=True, is_nn=is_nn
                    )
                    n_safe, _ = self._sqlite_sat_replace_parts(
                        f"{mv_table}.{self._q(neg_col)}", old_v, new_v, positive=False, is_nn=is_nn
                    )
                    sumpn_guard = f" AND {p_safe} AND {n_safe}"
                exact_c = (
                    f"({counter_guard}"
                    f"typeof({old_v}) IN ('integer', 'null') "
                    f"AND typeof({new_v}) IN ('integer', 'null') "
                    f"AND typeof({mv_table}.{q_col}) IN ('integer', 'null') "
                    f"AND typeof({step1}) IN ('integer', 'null') "
                    f"AND typeof({raw_fold}) IN ('integer', 'null')"
                    f"{sumpn_guard}"
                    f"{self._sqlite_sum_raise_guard(mv_table, col_alias)})"
                )
            same_fold_conds.append(exact_c)
            return f"(CASE WHEN {exact_c} THEN {raw_fold} ELSE {mv_table}.{q_col} END)"

        sum_assignments: List[str] = []
        cnt_assignments: List[str] = []
        updated_cols: Set[str] = {q_row_count}

        for item in work_items:
            if not item.is_aggregate or self._is_reader_derived_avg_item(item):
                continue
            q_col = self._q(item.alias)
            if q_col in updated_cols:
                continue
            ekey = expr_key_fn(item)
            if item.agg_func == AggFunc.COUNT_STAR and not item.filter_where:
                updated_cols.add(q_col)
                continue
            if item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL):
                updated_cols.add(q_col)
                if _is_not_null_unfiltered(item):
                    continue
                old_v = self._effective_agg_value_expr(item, record_prefix="OLD")
                new_v = self._effective_agg_value_expr(item, record_prefix="NEW")
                old_inc = f"(CASE WHEN ({old_v}) IS NOT NULL THEN 1 ELSE 0 END)"
                new_inc = f"(CASE WHEN ({new_v}) IS NOT NULL THEN 1 ELSE 0 END)"
                cnt_assignments.append(f"{q_col} = {mv_table}.{q_col} - {old_inc} + {new_inc}")
            elif item.agg_func == AggFunc.SUM:
                updated_cols.add(q_col)
                cnt_c = col_nonnull_count_map[ekey]
                sum_assignments.append(
                    f"{q_col} = {_same_sum_fold(item, item.alias, cnt_c, is_real_accum=False)}"
                )
            elif item.agg_func == AggFunc.TOTAL:
                updated_cols.add(q_col)
                old_v = self._effective_agg_value_expr(item, record_prefix="OLD")
                new_v = self._effective_agg_value_expr(item, record_prefix="NEW")
                old_f = f"(CASE WHEN ({old_v}) IS NULL THEN 0.0 ELSE 1.0 * ({old_v}) END)"
                new_f = f"(CASE WHEN ({new_v}) IS NULL THEN 0.0 ELSE 1.0 * ({new_v}) END)"
                raw_tot = f"({mv_table}.{q_col} - {old_f} + {new_f})"
                if ekey in acnt_map or self._sqlite_strict_integer_aggregate_arg(item):
                    q_acnt = self._q(acnt_map[ekey]) if ekey in acnt_map else None
                    counter_guard = f"{mv_table}.{q_acnt} = 0 AND " if q_acnt is not None else ""
                    exact_c = (
                        f"({counter_guard}"
                        f"typeof({old_v}) IN ('integer', 'null') "
                        f"AND typeof({new_v}) IN ('integer', 'null') "
                        f"AND typeof({mv_table}.{q_col}) = 'real' "
                        f"AND ABS({mv_table}.{q_col}) + ABS(1.0 * COALESCE({old_v}, 0)) "
                        f"+ ABS(1.0 * COALESCE({new_v}, 0)) < {self._SQLITE_EXACT_FLOAT_LIMIT})"
                    )
                    same_fold_conds.append(exact_c)
                    sum_assignments.append(
                        f"{q_col} = (CASE WHEN {exact_c} THEN {raw_tot} ELSE {mv_table}.{q_col} END)"
                    )
                else:
                    sum_assignments.append(f"{q_col} = {raw_tot}")

        for ekey, cnt_col in col_nonnull_count_map.items():
            q_cnt = self._q(cnt_col)
            if q_cnt in updated_cols:
                continue
            updated_cols.add(q_cnt)
            it = ekey_to_item[ekey]
            if _is_not_null_unfiltered(it):
                continue
            old_v = self._effective_agg_value_expr(it, record_prefix="OLD")
            new_v = self._effective_agg_value_expr(it, record_prefix="NEW")
            old_inc = f"(CASE WHEN ({old_v}) IS NOT NULL THEN 1 ELSE 0 END)"
            new_inc = f"(CASE WHEN ({new_v}) IS NOT NULL THEN 1 ELSE 0 END)"
            cnt_assignments.append(f"{q_cnt} = {mv_table}.{q_cnt} - {old_inc} + {new_inc}")

        for ekey, sum_col in col_sum_map.items():
            q_sum = self._q(sum_col)
            if q_sum in updated_cols:
                continue
            updated_cols.add(q_sum)
            it = ekey_to_item[ekey]
            cnt_c = col_nonnull_count_map[ekey]
            sum_assignments.append(
                f"{q_sum} = {_same_sum_fold(it, sum_col, cnt_c, is_real_accum=(self.dialect == Dialect.SQLITE))}"
            )

        for ekey, acnt_col in acnt_map.items():
            it = ekey_to_item[ekey]
            q_acnt = self._q(acnt_col)
            old_a = self._sqlite_is_approx_value_sql(
                self._effective_agg_value_expr(it, record_prefix="OLD")
            )
            new_a = self._sqlite_is_approx_value_sql(
                self._effective_agg_value_expr(it, record_prefix="NEW")
            )
            cnt_assignments.append(f"{q_acnt} = {mv_table}.{q_acnt} - {old_a} + {new_a}")
        for ekey, (sumpos_col, sumneg_col) in sumpn_map.items():
            it = ekey_to_item[ekey]
            is_nn = _is_not_null_unfiltered(it)
            old_v = self._effective_agg_value_expr(it, record_prefix="OLD")
            new_v = self._effective_agg_value_expr(it, record_prefix="NEW")
            for col_name, is_pos in ((sumpos_col, True), (sumneg_col, False)):
                q_sp = self._q(col_name)
                _, upd = self._sqlite_sat_replace_parts(
                    f"{mv_table}.{q_sp}", old_v, new_v, positive=is_pos, is_nn=is_nn
                )
                cnt_assignments.append(f"{q_sp} = {upd}")
        if self._sqlite_dirty_needed():
            cnt_assignments.append(self._sqlite_dirty_fold_assignment(mv_table, same_fold_conds))

        # MySQL evaluates SET left-to-right: SUM expressions read mv.cnt before
        # cnt columns are updated, so sum_assignments must precede cnt_assignments.
        ordered_same = sum_assignments + cnt_assignments
        if not ordered_same:
            # Every aggregate is an unfiltered COUNT(*) or a COUNT/SUM of a
            # NOT NULL column that needs no fold: a row that keeps its group
            # (same key, same projected values) changes nothing stored, so
            # SQLite skips the retract / upsert / cleanup sequence (an empty
            # statement list). MySQL keeps its trigger shape.
            if self.dialect != Dialect.SQLITE:
                return None, None
            # A dirty-group recompute exists only with dirty tracking, whose fold
            # assignment makes ``ordered_same`` non-empty: skipping here is exact.
            assert not recompute_new, "a dirty-group recompute needs its fold assignment"
            return same_cond, []

        grp_pred_new = self._group_match_predicate_tier1(mv_table, "NEW")
        same_stmts: List[str] = [
            f"UPDATE {mv_table}\n"
            f"    SET {', '.join(ordered_same)}\n"
            f"    WHERE {grp_pred_new};"
        ]
        if self.dialect == Dialect.SQLITE and recompute_new:
            same_stmts.append(recompute_new)
        return same_cond, same_stmts

    def _build_tier1_triggers(
        self,
        view_name: str,
        mv_table: str,
        base_t: str,
        row_count_col: str,
        col_nonnull_count_map: Dict[str, str],
        col_sum_map: Dict[str, str],
        col_sum2_map: Dict[str, str],
        col_true_cnt_map: Dict[str, str],
        distinct_aux_tables: Dict[str, Tuple[str, SelectItem, str]],
        expr_key_fn: Callable[[SelectItem], str],
        initial_populate_sqls: Optional[Sequence[str]] = None,
        pg_bracket: Optional[PgStatementBracket] = None,
    ) -> Tuple[List[str], List[str], List[str]]:
        plus_new_stmts = self._build_plus_delta_statements(
            mv_table,
            row_count_col,
            col_nonnull_count_map,
            col_sum_map,
            col_sum2_map,
            col_true_cnt_map,
            distinct_aux_tables,
            expr_key_fn,
            record_prefix="NEW",
        )
        minus_old_del_stmts, _ = self._build_minus_delta_statements(
            mv_table,
            row_count_col,
            col_nonnull_count_map,
            col_sum_map,
            col_sum2_map,
            col_true_cnt_map,
            distinct_aux_tables,
            expr_key_fn,
            record_prefix="OLD",
            include_delete_zero_mv=True,
        )
        minus_old_upd_stmts, delete_zero_mv_stmt = self._build_minus_delta_statements(
            mv_table,
            row_count_col,
            col_nonnull_count_map,
            col_sum_map,
            col_sum2_map,
            col_true_cnt_map,
            distinct_aux_tables,
            expr_key_fn,
            record_prefix="OLD",
            include_delete_zero_mv=False,
        )
        # SQLite SUM/TOTAL/AVG: fold steps only fold exactly or mark the group
        # dirty; dirty groups are recomputed natively once all fold steps of the
        # trigger have run (for UPDATE: after both the OLD and the NEW step).
        recompute_new = self._sqlite_recompute_dirty_stmt(mv_table, "NEW", col_sum_map, expr_key_fn)
        recompute_old = self._sqlite_recompute_dirty_stmt(mv_table, "OLD", col_sum_map, expr_key_fn)
        refresh_grp_old = self._sqlite_refresh_group_keys_stmts(
            mv_table, record_prefix="OLD"
        ) + self._key_spelling_refresh_stmts(mv_table, record_prefix="OLD")
        if recompute_new is None and recompute_old is None:
            # PostgreSQL/MySQL order-sensitive aggregates: a separate statement
            # after the fold statements, which locked the group row(s).
            recompute_new = self._pgmy_native_recompute_stmt(
                mv_table, self._group_match_predicate_tier1(mv_table, "NEW"), record_prefix="NEW"
            )
            recompute_old = self._pgmy_native_recompute_stmt(
                mv_table, self._group_match_predicate_tier1(mv_table, "OLD"), record_prefix="OLD"
            )
        plus_upd_stmts = list(plus_new_stmts)
        upd_cleanup_stmts = [delete_zero_mv_stmt] if delete_zero_mv_stmt else []
        if refresh_grp_old:
            minus_old_del_stmts = minus_old_del_stmts + refresh_grp_old
            upd_cleanup_stmts = upd_cleanup_stmts + refresh_grp_old
        if recompute_new and recompute_old:
            plus_new_stmts = plus_new_stmts + [recompute_new]
            plus_upd_stmts = plus_upd_stmts + [recompute_new]
            minus_old_del_stmts = minus_old_del_stmts + [recompute_old]
            upd_cleanup_stmts = upd_cleanup_stmts + [recompute_old]

        where_new = (
            self._rewrite_expr_for_record(self.view.where_clause, "NEW")
            if self.view.where_clause
            else None
        )
        where_old = (
            self._rewrite_expr_for_record(self.view.where_clause, "OLD")
            if self.view.where_clause
            else None
        )
        wm_pk_col = self._watermark_pk_column()
        if wm_pk_col:
            q_pk = self._quote_pk_range_col(wm_pk_col)
            view_lit = self.db_view_name.replace("'", "''")
            wm_new = (
                f"NOT EXISTS (SELECT 1 FROM {self.watermark_catalog_table} "
                f"WHERE view_name = '{view_lit}' AND backfill_active = 1 "
                f"AND (backfill_cursor_pk IS NULL OR (NEW.{q_pk} > backfill_cursor_pk AND NEW.{q_pk} <= backfill_max_pk)))"
            )
            wm_old = (
                f"NOT EXISTS (SELECT 1 FROM {self.watermark_catalog_table} "
                f"WHERE view_name = '{view_lit}' AND backfill_active = 1 "
                f"AND (backfill_cursor_pk IS NULL OR (OLD.{q_pk} > backfill_cursor_pk AND OLD.{q_pk} <= backfill_max_pk)))"
            )
            where_new = f"({where_new}) AND ({wm_new})" if where_new else wm_new
            where_old = f"({where_old}) AND ({wm_old})" if where_old else wm_old

        same_grp_cond, same_grp_stmts = self._build_same_group_update_plan(
            mv_table=mv_table,
            row_count_col=row_count_col,
            col_nonnull_count_map=col_nonnull_count_map,
            col_sum_map=col_sum_map,
            distinct_aux_tables=distinct_aux_tables,
            expr_key_fn=expr_key_fn,
            wm_pk_col=wm_pk_col,
            recompute_new=recompute_new,
        )

        trunc_stmts = [
            f"DELETE FROM {aux_tbl};" for aux_tbl, _, _ in distinct_aux_tables.values()
        ] + [f"DELETE FROM {mv_table};"]
        if not self._effective_group_by_exprs and initial_populate_sqls:
            trunc_stmts.extend(initial_populate_sqls)

        pg_ai_body: Optional[str] = None
        pg_ad_body: Optional[str] = None
        pg_au_body: Optional[str] = None
        if self.dialect == Dialect.POSTGRES:
            trunc_stmts = [
                f"DELETE FROM {aux_tbl};" for aux_tbl, _, _ in distinct_aux_tables.values()
            ] + [f"DELETE FROM {mv_table};"] + list(initial_populate_sqls or [])
            pg_bodies = self._pg_single_table_aggregate_bodies(
                mv_table=mv_table,
                row_count_col=row_count_col,
                col_nonnull_count_map=col_nonnull_count_map,
                col_sum_map=col_sum_map,
                col_sum2_map=col_sum2_map,
                col_true_cnt_map=col_true_cnt_map,
                distinct_aux_tables=distinct_aux_tables,
                expr_key_fn=expr_key_fn,
            )
            pg_ai_body, pg_au_body, pg_ad_body = pg_bodies["INSERT"], pg_bodies["UPDATE"], pg_bodies["DELETE"]

        mysql_prelock = self._mysql_group_prelock(mv_table, row_count_col)


        return self._emit_dialect_triggers_for_table(
            view_name=view_name,
            base_t=base_t,
            mysql_prelock=mysql_prelock,
            mysql_same_group_cond=same_grp_cond if self.dialect == Dialect.MYSQL else None,
            mysql_same_group_stmts=same_grp_stmts if self.dialect == Dialect.MYSQL else None,
            sqlite_same_group_cond=same_grp_cond if self.dialect == Dialect.SQLITE else None,
            sqlite_same_group_stmts=same_grp_stmts if self.dialect == Dialect.SQLITE else None,
            ins_stmts=plus_new_stmts,
            del_stmts=minus_old_del_stmts,
            upd_old_stmts=minus_old_upd_stmts,
            upd_new_stmts=plus_upd_stmts,
            upd_cleanup_old_stmts=upd_cleanup_stmts,
            trunc_stmts=trunc_stmts,
            where_new=where_new,
            where_old=where_old,
            update_key_columns=[wm_pk_col] if wm_pk_col else None,
            sqlite_scan_order_columns=self._sqlite_scan_order_key_columns(),
            sqlite_scan_order_guard=self._sqlite_scan_order_guard(mv_table, col_sum_map),
            pg_ai_body=pg_ai_body,
            pg_ad_body=pg_ad_body,
            pg_au_body=pg_au_body,
            pg_bracket=pg_bracket,
        )

