"""Tier 1D: Z-set maintenance for GROUP BY over UNION ALL branches."""

from __future__ import annotations

import hashlib
import re
from types import MappingProxyType
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from .._host import MixinHost
from ..dialects.pg_statement import SIGN, PgAggregateSpec, PgDeltaSource, PgStatementBracket
from ..engines import (
    AggFunc,
    Dialect,
    EngineSubdialect,
    MaintenanceStrategy,
    UnsupportedMaterializedViewError,
    _SIMPLE_IDENT_RE,
    _SQL_RESERVED_KEYWORDS,
    _sqlglot_dialect,
)
from ..logical_ir import (
    ColumnDef,
    IncrementalBackfillSpec,
    JoinSpec,
    MaterializedViewPlan,
    SelectItem,
    TableSchema,
    ViewIndexSpec,
    ViewSpec,
)
from ..sql_frontend import (
    _contains_aggregate_call,
    _extract_set_op_branches_from_ast,
    _extract_verbatim_cte_or_subquery_sql,
    _is_simple_column_expr,
    _is_word_or_ident_token,
    _parse_single_agg_expr,
    _sanitize_ident,
    _split_top_level,
    _tokenize_sql,
    _unquote_ident,
    _unwrap_outer_parens,
    build_create_view_sql,
    build_insert_select_sql,
    build_select_sql,
    parse_sql_ast,
    parse_view_ast,
    quote_sql_identifier,
)


class Tier1UnionAllAggMixin(MixinHost):
    def _compile_tier1_union_all_agg(self) -> MaterializedViewPlan:
        """
        Compiles an aggregation query over a `UNION ALL` CTE or derived subquery into Tier 1 O(1)
        per-branch algebraic delta triggers.
        """
        grp_exprs = list(self._effective_group_by_exprs)
        branch_specs = self._union_all_branch_specs

        # Check if all group_by columns are NOT NULL across every UNION ALL branch
        uall_has_nullable = False
        if grp_exprs:
            first_b_aliases = [it.alias.lower() for it in branch_specs[0].select_items]
            seen_g_al: Set[str] = set()
            for g_expr in grp_exprs:
                g_s = g_expr.strip()
                if _is_simple_column_expr(g_s, dialect=self.dialect):
                    g_parts = _split_top_level(g_s, ".", dialect=self.dialect)
                    g_id = _unquote_ident(g_parts[-1], dialect=self.dialect).lower() if g_parts else ""
                else:
                    g_id = ""
                if not g_id or g_id not in first_b_aliases:
                    uall_has_nullable = True
                    break
                col_pos = first_b_aliases.index(g_id)
                for bs in branch_specs:
                    b_it = bs.select_items[col_pos]
                    ts_b = self._schemas_lower[bs.base_table.lower()]
                    c_b = ts_b.columns.get(b_it.source_col or "") if b_it.source_col else None
                    if c_b is None or not c_b.not_null:
                        uall_has_nullable = True
                        break
                if uall_has_nullable:
                    break
                al_g = self._group_col_alias(g_expr).lower()
                if al_g in seen_g_al:
                    uall_has_nullable = True
                    break
                seen_g_al.add(al_g)
        scoped = self.with_ir(
            uall_has_nullable_grp=uall_has_nullable,
            uall_orig_grp_exprs=tuple(grp_exprs),
        )
        return scoped._compile_tier1_union_all_agg_with_context()

    def _compile_tier1_union_all_agg_with_context(self) -> MaterializedViewPlan:
        view_name = self.view.view_name
        mv_table = self._backing_table_name()
        work_items = list(self._working_select_items)
        grp_exprs = list(self._effective_group_by_exprs)
        inner_u_sql = self._union_all_inner_sql
        u_alias = self._union_all_sub_alias
        branch_specs = self._union_all_branch_specs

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

        has_nullable_grp = self._has_nullable_group_col()
        use_pg_nnd = self._pg_use_native_nnd_key()
        pk_cols = self._tier1_pk_cols()

        col_defs_sql: List[str] = []
        user_columns: List[str] = [it.alias for it in self.view.select_items]
        pk_type = self._canonical_group_pk_type()

        if not grp_exprs:
            col_defs_sql.append("__mv_global_id INTEGER NOT NULL PRIMARY KEY")
        elif has_nullable_grp and not use_pg_nnd:
            col_defs_sql.append(f"__mv_pk {pk_type} NOT NULL PRIMARY KEY")

        # Build a synthetic context whose primary_schema holds the widened common
        # column types across all UNION ALL branches (aligned positionally).
        first_b = branch_specs[0]
        merged_ctx = self._union_all_common_ctx(branch_specs)
        # The type each group key is grouped in: widened across the branches (the
        # backing column's type), not the type of any one branch's column. Every
        # branch encodes its key text in it, so equal keys from different branches
        # share one text (MySQL/MariaDB; see _mysql_typed_key_value).
        uall_key_types: Optional[Tuple[Optional[str], ...]] = (
            tuple(
                merged_ctx._infer_expr_storage_type_or_none(
                    SelectItem(raw_expr=g, alias=self._group_col_alias(g), is_aggregate=False)
                )
                for g in grp_exprs
            )
            if self.dialect == Dialect.MYSQL
            else None
        )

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
                    fake_it = SelectItem(raw_expr=g_expr, alias=mv_col, is_aggregate=False)
                    dt = merged_ctx._infer_expr_storage_type(fake_it)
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
                # SQLite: a stored SUM may hold the RAISE marker
                # (_sqlite_nonraising_sum_sql); AVG keeps its own TOTAL-based sum.
                if not has_var_for_ekey and not self._is_sqlite_resolved_sum(item):
                    col_sum_map[ekey] = self._q(item.alias)

        group_mv_cols: List[str] = []
        for g in grp_exprs:
            mc = self._group_col_alias(g)
            if mc not in group_mv_cols:
                group_mv_cols.append(mc)
        indexed_cols_lower = self._indexed_column_names_lower(group_mv_cols)

        for item in work_items:
            if not item.is_aggregate:
                if self.dialect == Dialect.SQLITE:
                    dt = "BLOB" + self._sqlite_key_collate_suffix(item.raw_expr)
                else:
                    dt = merged_ctx._infer_expr_storage_type(item)
                    if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT" and item.alias.lower() in indexed_cols_lower:
                        dt = "VARCHAR(255)"
                if self.dialect == Dialect.MYSQL:
                    dt = dt + self._key_col_collate_suffix(item.raw_expr, dt)
                nn = " NOT NULL" if (grp_exprs and not has_nullable_grp) else ""
                col_defs_sql.append(f"{self._q(item.alias)} {dt}{nn}")
            else:
                # Derive aggregate storage type from the widened common branch schema.
                storage_type = merged_ctx._infer_expr_storage_type(item)
                if self.dialect == Dialect.MYSQL and storage_type.upper() == "TEXT" and item.alias.lower() in indexed_cols_lower:
                    storage_type = "VARCHAR(255)"
                if item.agg_func in (AggFunc.COUNT_STAR, AggFunc.COUNT_COL):
                    col_defs_sql.append(f"{self._q(item.alias)} {storage_type} NOT NULL DEFAULT 0")
                elif item.agg_func == AggFunc.TOTAL:
                    # SQLite TOTAL returns NULL when the floating-point sum is
                    # NaN (e.g. inf + -inf); NOT NULL would reject the write.
                    total_nn = "" if self.dialect == Dialect.SQLITE else " NOT NULL"
                    col_defs_sql.append(f"{self._q(item.alias)} {storage_type}{total_nn} DEFAULT 0.0")
                else:
                    col_defs_sql.append(f"{self._q(item.alias)} {storage_type}")

        if count_star_alias is None:
            col_defs_sql.append(f"{row_count_col} {self._int_type()} NOT NULL DEFAULT 0")

        def _union_arg_is_not_null(item: SelectItem) -> bool:
            """Whether COUNT(arg) provably equals the UNION ALL group's row count.

            UNION ALL output columns are positional: the outer query names them
            by the first branch's aliases, and every other branch contributes
            the item at the same position whatever its own alias is. The
            argument must therefore resolve (AST, not text) to one output
            column, and that position must be a plain NOT NULL source column in
            every branch. Expressions, FILTER and DISTINCT never qualify, and
            any missing or ambiguous metadata keeps a dedicated counter.
            """
            if item.filter_where or item.is_distinct or not item.arg_expr:
                return False
            try:
                node = parse_sql_ast(item.arg_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return False
            if not (isinstance(node, sqlglot_exp.Column) and isinstance(node.this, sqlglot_exp.Identifier)):
                return False
            qualifier = node.table
            if qualifier and qualifier.lower() != (u_alias or "").lower():
                return False
            name = node.name.lower()
            width = len(branch_specs[0].select_items)
            positions = [
                pos for pos, it in enumerate(branch_specs[0].select_items) if it.alias.lower() == name
            ]
            if len(positions) != 1:
                return False
            pos = positions[0]
            for branch in branch_specs:
                if len(branch.select_items) != width:
                    return False
                branch_item = branch.select_items[pos]
                if branch_item.is_aggregate or not branch_item.source_col:
                    return False
                schema = self._schemas_lower.get(branch.base_table.lower())
                if schema is None:
                    return False
                src = branch_item.source_col.lower()
                columns = [c for c_name, c in schema.columns.items() if c_name.lower() == src]
                if len(columns) != 1 or not columns[0].not_null:
                    return False
            return True

        aux_idx = 0
        for item in work_items:
            if not item.is_aggregate or item.agg_func is None:
                continue
            ekey = _expr_key(item)
            safe_id = _sanitize_ident(item.alias)
            if item.agg_func in (
                AggFunc.SUM,
                AggFunc.AVG,
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
                AggFunc.BIT_XOR,
                AggFunc.BOOL_AND,
                AggFunc.BOOL_OR,
            ) or (item.agg_func == AggFunc.COUNT_STAR and item.filter_where):
                if item.agg_func == AggFunc.COUNT_STAR and item.filter_where:
                    col_nonnull_count_map[ekey] = self._q(item.alias)
                elif ekey not in col_nonnull_count_map:
                    if _union_arg_is_not_null(item):
                        # For UNION ALL, COUNT(arg) equals the group's row
                        # count only when arg is NOT NULL in every branch.
                        col_nonnull_count_map[ekey] = row_count_col
                    else:
                        aux_idx += 1
                        cnt_col = f"__mv_cnt_{safe_id}_{aux_idx}"
                        col_nonnull_count_map[ekey] = cnt_col
                        col_defs_sql.append(f"{cnt_col} {self._int_type()} NOT NULL DEFAULT 0")

            # Natively recomputed aggregates (PostgreSQL) need no running sums.
            hidden_sums_needed = not merged_ctx._pgmy_native_recompute_item(item)
            if hidden_sums_needed and item.agg_func in (
                AggFunc.AVG,
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                if ekey not in col_sum_map:
                    aux_idx += 1
                    sum_col = f"__mv_sum_{safe_id}_{aux_idx}"
                    col_sum_map[ekey] = sum_col
                    col_defs_sql.append(f"{sum_col} {merged_ctx._var_accum_type(item)}")

            if hidden_sums_needed and item.agg_func in (
                AggFunc.VAR_POP,
                AggFunc.VAR_SAMP,
                AggFunc.STDDEV_POP,
                AggFunc.STDDEV_SAMP,
            ):
                if ekey not in col_sum2_map:
                    aux_idx += 1
                    s2_prefix = "__mv_m2_" if self.dialect == Dialect.SQLITE else "__mv_sum2_"
                    sum2_col = f"{s2_prefix}{safe_id}_{aux_idx}"
                    col_sum2_map[ekey] = sum2_col
                    col_defs_sql.append(f"{sum2_col} {merged_ctx._var_accum_type(item, squared=True)}")

            if item.agg_func in (AggFunc.BOOL_AND, AggFunc.BOOL_OR):
                if ekey not in col_true_cnt_map:
                    aux_idx += 1
                    tcnt_col = f"__mv_tcnt_{safe_id}_{aux_idx}"
                    col_true_cnt_map[ekey] = tcnt_col
                    col_defs_sql.append(f"{tcnt_col} {self._int_type()} NOT NULL DEFAULT 0")

        if grp_exprs and not has_nullable_grp:
            col_defs_sql.append(f"PRIMARY KEY ({', '.join(self._q(c) for c in pk_cols)})")
        elif use_pg_nnd:
            col_defs_sql.append(f"UNIQUE NULLS NOT DISTINCT ({', '.join(self._q(c) for c in pk_cols)})")

        backing_table_ddl = self._create_table_ddl(
            mv_table,
            col_defs_sql,
            is_backing_store=True,
            pk_cols=pk_cols if (grp_exprs and not has_nullable_grp) else None,
        )
        stored_work_aliases_lower = {it.alias.lower() for it in work_items if it.alias}
        backing_col_map = {
            u_col: re.sub(
                r'\s+AS\s+(?:"(?:""|[^"])+"|`(?:``|[^`])+`|\[[^\]]+\]|[A-Za-z0-9_]+)\s*$',
                "",
                expr_s,
                flags=re.IGNORECASE,
            )
            for u_col, expr_s in self._compound_reader_exprs.items()
            if expr_s != u_col and ("__mv_elem_" in expr_s or u_col.lower() not in stored_work_aliases_lower)
        }
        can_pg15_unique_nnd = (
            bool(grp_exprs)
            and has_nullable_grp
            and not use_pg_nnd
            and len(set(c.lower() for c in group_mv_cols)) == len(grp_exprs)
        )
        index_ddls, index_names = self._build_all_index_ddls(
            mv_table=mv_table,
            auto_group_cols=group_mv_cols,
            has_pk_on_group_cols=(bool(grp_exprs) and (not has_nullable_grp or use_pg_nnd)),
            backing_col_map=backing_col_map,
            unique_group_nulls_not_distinct=can_pg15_unique_nnd,
        )
        reader_select_override = [
            self._compound_reader_exprs.get(u_col, u_col) for u_col in user_columns
        ]
        reader_having = self._rewritten_having_clause
        # SQLite SUM columns hold the RAISE marker where the original view
        # raises "integer overflow" (see _sqlite_nonraising_sum_sql).
        sum_reader_map = self._sqlite_sum_reader_map(mv_table)
        if sum_reader_map:
            reader_select_override = [
                self._replace_reader_col_refs(expr_s, sum_reader_map, preserve_alias=True, strict=True)
                if expr_s.strip().lower() != u_col.strip().lower()
                else (
                    f"{sum_reader_map[u_col.lower()]} AS {self._q(u_col)}"
                    if u_col.lower() in sum_reader_map
                    else expr_s
                )
                for u_col, expr_s in zip(user_columns, reader_select_override)
            ]
            if reader_having:
                reader_having = self._replace_reader_col_refs(reader_having, sum_reader_map, strict=True)
        reader_view_ddl, ro_trigs, ro_trig_names, ro_fn_names = (
            self._build_readonly_view_and_triggers(
                view_name,
                mv_table,
                user_columns,
                select_exprs_override=reader_select_override,
                extra_where_filter=reader_having,
            )
        )

        target_cols: List[str] = []
        select_exprs: List[str] = []
        if not grp_exprs:
            target_cols.append("__mv_global_id")
            select_exprs.append("1")
        elif has_nullable_grp and not use_pg_nnd:
            target_cols.append("__mv_pk")
            select_exprs.append(self._canonical_group_pk_expr(grp_exprs, key_types=uall_key_types))

        seen_hidden: Set[str] = set()
        for g_expr in grp_exprs:
            mv_col = self._group_col_alias(g_expr)
            if mv_col.lower() not in non_agg_aliases_lower and mv_col.lower() not in seen_hidden:
                seen_hidden.add(mv_col.lower())
                target_cols.append(mv_col)
                select_exprs.append(g_expr)

        for item in work_items:
            target_cols.append(item.alias)
            if not item.is_aggregate:
                select_exprs.append(item.raw_expr)
            else:
                select_exprs.append(self._populate_agg_expr(item))

        if count_star_alias is None:
            target_cols.append(row_count_col)
            select_exprs.append("COUNT(*)")

        ekey_to_item: Dict[str, SelectItem] = {
            _expr_key(it): it for it in work_items if it.is_aggregate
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
            include_distinct_keyword=False,
        )

        w_sql = f"\nWHERE {self.view.where_clause}" if self.view.where_clause else ""
        grp_for_q = self._group_by_exprs_for_query(
            grp_exprs, include_canonical_pk=(has_nullable_grp and not use_pg_nnd), key_types=uall_key_types
        )
        g_sql = f"\nGROUP BY {', '.join(grp_for_q)}" if grp_for_q else ""

        q_u_alias = self._q(u_alias)
        sel_kw = merged_ctx._mysql_groupby_select_keyword()
        sqlite_uall_resolved_sums = {
            self._q(it.alias): it
            for it in work_items
            if it.is_aggregate and self._is_sqlite_resolved_sum(it)
        }
        if sqlite_uall_resolved_sums:
            reserved_u = {u_alias.lower()} | {b.base_table.lower() for b in branch_specs}
            init_alias = "__mv_init"
            while init_alias.lower() in reserved_u:
                init_alias += "_"
            aliased_u_init = ", ".join(f"{ex} AS {col}" for col, ex in zip(q_target_cols, select_exprs))
            u_corr_conds: List[str] = []
            if self.view.where_clause:
                u_corr_conds.append(f"({self.view.where_clause})")
            for g_expr in grp_exprs:
                mv_col = self._q(self._group_col_alias(g_expr))
                u_corr_conds.append(
                    self._null_safe_eq(f"({g_expr})", f"{init_alias}.{mv_col}", is_nullable=True)
                )
            u_corr_where = f" WHERE {' AND '.join(u_corr_conds)}" if u_corr_conds else ""
            outer_u_exprs: List[str] = []
            for q_c in q_target_cols:
                if q_c in sqlite_uall_resolved_sums:
                    it_s = sqlite_uall_resolved_sums[q_c]
                    eff_s = self._effective_agg_value_expr(it_s, record_prefix=None)
                    res_rows = (
                        f"(SELECT {self._sqlite_sum_resolver_input(eff_s)} "
                        f"FROM (\n{inner_u_sql}\n) AS {q_u_alias}{u_corr_where})"
                    )
                    res_s = self._sqlite_sum_resolver_sql(res_rows)
                    outer_u_exprs.append(self._sqlite_resolved_sum_sql(f"{init_alias}.{q_c}", res_s))
                else:
                    outer_u_exprs.append(f"{init_alias}.{q_c}")
            initial_populate_sql = (
                f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                f"SELECT {', '.join(outer_u_exprs)}\n"
                f"FROM (\n{sel_kw} {aliased_u_init} FROM (\n{inner_u_sql}\n) AS {q_u_alias}{w_sql}{g_sql}\n) AS {init_alias};"
            )
        else:
            initial_populate_sql = (
                f"INSERT INTO {mv_table} ({', '.join(q_target_cols)})\n"
                f"{sel_kw} {', '.join(select_exprs)} FROM (\n{inner_u_sql}\n) AS {q_u_alias}{w_sql}{g_sql};"
            )

        # Group branches by canonical base table (case-insensitive) and generate per-branch delta statements
        by_table_lower: Dict[str, Tuple[str, List[ViewSpec]]] = {}
        for bs in branch_specs:
            t_low = bs.base_table.lower()
            if t_low not in by_table_lower:
                canon_name = self._schemas_lower[t_low].name if t_low in self._schemas_lower else bs.base_table
                by_table_lower[t_low] = (canon_name, [])
            by_table_lower[t_low][1].append(bs)
        by_table: Dict[str, List[ViewSpec]] = {
            canon_name: b_items for canon_name, b_items in by_table_lower.values()
        }

        orig_view = self.view
        orig_work_items = list(self._working_select_items)
        orig_grp_exprs = tuple(self._effective_group_by_exprs)
        orig_grp_aliases = [self._group_col_alias(g) for g in orig_grp_exprs]

        trigger_ddls: List[str] = []
        trig_names: List[str] = []
        fn_names: List[str] = []
        aux_ddls: List[str] = []
        aux_names: List[str] = []

        pg_spec: Optional[PgAggregateSpec] = None
        pg_reconcile_fn: Optional[str] = None
        pg_stg_info: Dict[str, Tuple[str, List[str]]] = {}
        pg_reconcile_sources: List[PgDeltaSource] = []
        pg_trunc_cleanup = ""
        if self.dialect == Dialect.POSTGRES:
            def _uall_recompute_group_keys(exprs: Sequence[str]) -> str:
                u_conds: List[str] = []
                if self.view.where_clause:
                    u_conds.append(f"({self.view.where_clause})")
                for og in orig_grp_exprs:
                    rhs_g = f"{mv_table}.{self._q(self._group_col_alias(og))}"
                    u_conds.append(self._null_safe_eq(f"({og})", f"({rhs_g})", is_nullable=True))
                w_u = f" WHERE {' AND '.join(u_conds)}" if u_conds else ""
                sel_cols = ", ".join(f"({e}) AS __mv_l{idx}" for idx, e in enumerate(exprs))
                return f"SELECT {sel_cols} FROM ({inner_u_sql}) AS {u_alias}{w_u} LIMIT 1"

            pg_spec = PgAggregateSpec(
                mv_table=mv_table,
                row_count_col=row_count_col,
                items=orig_work_items,
                grp_exprs=orig_grp_exprs,
                has_nullable_grp=has_nullable_grp,
                pk_cols=pk_cols,
                nonnull_map=col_nonnull_count_map,
                sum_map=col_sum_map,
                sum2_map=col_sum2_map,
                tcnt_map=col_true_cnt_map,
                distinct_aux={},
                value_key=_expr_key,
                recompute=lambda it: self._build_recompute_subquery_raw(it, mv_table),
                native_recompute=lambda it: (
                    merged_ctx._requires_native_avg_recompute(it) or merged_ctx._pgmy_native_recompute_item(it)
                ),
                recompute_group_keys=_uall_recompute_group_keys,
                has_variable_numeric_scale=lambda e: (
                    merged_ctx._pg_expr_has_variable_numeric_scale(e)
                    or merged_ctx._pg_expr_has_nondet_collation(e)
                ),
                native_nulls_not_distinct=use_pg_nnd,
            )
            pg_reconcile_fn = self._pg_reconcile_fn_name()
            for st_base_t in by_table:
                stg_cols = self._pg_stage_cols_for_table(st_base_t)
                stg_tbl, stg_ddl, stg_idx, stg_idx_ddl = self._pg_join_stage_table_ddls(st_base_t, stg_cols)
                pg_stg_info[st_base_t] = (stg_tbl, stg_cols)
                aux_ddls.append(stg_ddl)
                aux_names.append(stg_tbl)
                index_ddls.append(stg_idx_ddl)
                index_names.append(stg_idx)
            pg_trunc_cleanup = "\n        ".join(
                f"DELETE FROM {stg_tbl} WHERE __mv_tx = pg_catalog.txid_current() AND __mv_seq = __mv_blk.__mv_bseq;"
                for stg_tbl, _ in pg_stg_info.values()
            )

        pg_group_aliases = {self._group_col_alias(g).lower() for g in orig_grp_exprs}
        for ref_idx, (base_t, b_list) in enumerate(by_table.items()):
            ts = self._schemas_lower[base_t.lower()]
            pg_sources: List[PgDeltaSource] = []
            ins_all: List[str] = []
            del_all: List[str] = []
            upd_old_all: List[str] = []
            upd_new_all: List[str] = []
            cleanup_all: List[str] = []
            refresh_grp_all: List[str] = []

            for bs in b_list:
                b_alias = bs.joins[0].alias if bs.joins else base_t
                b_type_ctx = self.with_ir(primary_schema=ts, view=bs)
                merged_cols_u = merged_ctx.primary_schema.columns if merged_ctx.primary_schema else {}
                col_subst: Dict[str, str] = {}
                for col_i, b_it in enumerate(bs.select_items):
                    u_col_orig = first_b.select_items[col_i].alias
                    u_col_name = u_col_orig.lower()
                    cleaned = re.sub(
                        rf"\b{re.escape(b_alias)}\.",
                        "",
                        b_it.raw_expr.strip(),
                        flags=re.IGNORECASE,
                    )
                    common_col = merged_cols_u.get(u_col_orig)
                    if (
                        self.dialect == Dialect.POSTGRES
                        and common_col is not None
                        and self._pg_branch_expr_needs_cast(b_it, b_type_ctx, common_col.data_type)
                    ):
                        col_subst[u_col_name] = f"({self._pg_cast_expr_to_type(cleaned, common_col.data_type)})"
                    else:
                        col_subst[u_col_name] = f"({cleaned})"

                def _subst_u(frag: Optional[str]) -> Optional[str]:
                    if frag is None:
                        return None
                    toks = _tokenize_sql(frag, read=_sqlglot_dialect(self.dialect))
                    if not toks:
                        return frag
                    out = []
                    cursor = 0
                    i = 0
                    n = len(toks)
                    while i < n:
                        tk = toks[i]
                        if (
                            _is_word_or_ident_token(tk)
                            and i + 2 < n
                            and toks[i + 1].token_type == SQLGlotTokenType.DOT
                            and _is_word_or_ident_token(toks[i + 2])
                        ):
                            if tk.text.lower() == u_alias.lower():
                                c_col = toks[i + 2].text.lower()
                                if tk.start > cursor:
                                    out.append(frag[cursor:tk.start])
                                out.append(col_subst.get(c_col, toks[i + 2].text))
                                cursor = toks[i + 2].end + 1
                                i += 3
                                continue
                        if _is_word_or_ident_token(tk):
                            is_after_dot = (i > 0 and toks[i - 1].token_type == SQLGlotTokenType.DOT)
                            is_before_dot = (i + 1 < n and toks[i + 1].token_type == SQLGlotTokenType.DOT)
                            is_fn = (
                                tk.token_type != SQLGlotTokenType.IDENTIFIER
                                and i + 1 < n
                                and toks[i + 1].token_type == SQLGlotTokenType.L_PAREN
                            )
                            if not is_after_dot and not is_before_dot and not is_fn:
                                c_low = tk.text.lower()
                                if c_low in col_subst:
                                    if tk.start > cursor:
                                        out.append(frag[cursor:tk.start])
                                    out.append(col_subst[c_low])
                                    cursor = tk.end + 1
                                    i += 1
                                    continue
                        i += 1
                    if cursor < len(frag):
                        out.append(frag[cursor:])
                    return "".join(out)

                mapped_work_items: List[SelectItem] = []
                orig_item_map: Dict[int, SelectItem] = {}
                mapped_nonnull: Dict[str, str] = {}
                mapped_sum: Dict[str, str] = {}
                mapped_sum2: Dict[str, str] = {}
                mapped_tcnt: Dict[str, str] = {}

                for orig_it in orig_work_items:
                    if not orig_it.is_aggregate:
                        new_it = SelectItem(
                            raw_expr=_subst_u(orig_it.raw_expr) or orig_it.raw_expr,
                            alias=orig_it.alias,
                            is_aggregate=False,
                        )
                    else:
                        new_it = SelectItem(
                            raw_expr=_subst_u(orig_it.raw_expr) or orig_it.raw_expr,
                            alias=orig_it.alias,
                            is_aggregate=True,
                            agg_func=orig_it.agg_func,
                            arg_expr=_subst_u(orig_it.arg_expr) if orig_it.arg_expr else orig_it.arg_expr,
                            extra_args=orig_it.extra_args,
                            is_distinct=orig_it.is_distinct,
                            filter_where=_subst_u(orig_it.filter_where),
                        )
                        orig_ekey = _expr_key(orig_it)
                        new_ekey = _expr_key(new_it)
                        if orig_ekey in col_nonnull_count_map:
                            mapped_nonnull[new_ekey] = col_nonnull_count_map[orig_ekey]
                        if orig_ekey in col_sum_map:
                            mapped_sum[new_ekey] = col_sum_map[orig_ekey]
                        if orig_ekey in col_sum2_map:
                            mapped_sum2[new_ekey] = col_sum2_map[orig_ekey]
                        if orig_ekey in col_true_cnt_map:
                            mapped_tcnt[new_ekey] = col_true_cnt_map[orig_ekey]
                    orig_item_map[id(new_it)] = orig_it
                    mapped_work_items.append(new_it)

                mapped_grps = tuple(_subst_u(g) or g for g in orig_grp_exprs)
                b_w = (
                    re.sub(rf"\b{re.escape(b_alias)}\.", "", bs.where_clause, flags=re.IGNORECASE)
                    if bs.where_clause
                    else None
                )
                o_w = _subst_u(orig_view.where_clause)
                comb_w = f"({b_w}) AND ({o_w})" if (b_w and o_w) else (b_w or o_w)

                # Derive immutable per-branch IR context without mutating compiler state
                branch_view = ViewSpec(
                    view_name=orig_view.view_name,
                    raw_select_sql=orig_view.raw_select_sql,
                    base_table=base_t,
                    joins=(JoinSpec(join_type="FROM", table_name=base_t, alias=base_t),),
                    referenced_tables=(base_t,),
                    select_items=tuple(mapped_work_items),
                    where_clause=orig_view.where_clause,
                    group_by_cols=mapped_grps,
                )
                branch_ctx = self.with_ir(
                    primary_schema=ts,
                    working_select_items=tuple(mapped_work_items),
                    effective_group_by_exprs=mapped_grps,
                    uall_grp_alias_map=MappingProxyType(
                        {mg: oa for mg, oa in zip(mapped_grps, orig_grp_aliases)}
                    ),
                    uall_orig_item_map=MappingProxyType(orig_item_map),
                    view=branch_view,
                    group_key_types=uall_key_types,
                )

                plus_b = branch_ctx._build_plus_delta_statements(
                    mv_table,
                    row_count_col,
                    mapped_nonnull,
                    mapped_sum,
                    mapped_sum2,
                    mapped_tcnt,
                    {},
                    _expr_key,
                    record_prefix="NEW",
                )
                minus_del_b, _ = branch_ctx._build_minus_delta_statements(
                    mv_table,
                    row_count_col,
                    mapped_nonnull,
                    mapped_sum,
                    mapped_sum2,
                    mapped_tcnt,
                    {},
                    _expr_key,
                    record_prefix="OLD",
                    include_delete_zero_mv=True,
                )
                minus_upd_b, del_zero_b = branch_ctx._build_minus_delta_statements(
                    mv_table,
                    row_count_col,
                    mapped_nonnull,
                    mapped_sum,
                    mapped_sum2,
                    mapped_tcnt,
                    {},
                    _expr_key,
                    record_prefix="OLD",
                    include_delete_zero_mv=False,
                )

                if self.dialect == Dialect.POSTGRES:
                    rec = "__mv_d"
                    pg_sources.append(PgDeltaSource(
                        from_sql=lambda signed, rec=rec: f"(\n        {signed}\n        ) AS {rec}",
                        sign=f"{rec}.{SIGN}",
                        where=branch_ctx._rewrite_expr_for_record(comb_w, rec) if comb_w else None,
                        keys=[branch_ctx._rewrite_expr_for_record(g, rec) for g in mapped_grps],
                        values={
                            _expr_key(orig_it): branch_ctx._effective_agg_value_expr(new_it, record_prefix=rec)
                            for orig_it, new_it in zip(orig_work_items, mapped_work_items)
                            if orig_it.is_aggregate
                        },
                        extras={
                            orig_it.alias.lower(): branch_ctx._rewrite_expr_for_record(new_it.raw_expr, rec)
                            for orig_it, new_it in zip(orig_work_items, mapped_work_items)
                            if not orig_it.is_aggregate and orig_it.alias.lower() not in pg_group_aliases
                        },
                    ))

                w_new_b = branch_ctx._rewrite_expr_for_record(comb_w, "NEW") if comb_w else None
                w_old_b = branch_ctx._rewrite_expr_for_record(comb_w, "OLD") if comb_w else None
                refresh_grp_b = branch_ctx._sqlite_refresh_group_keys_stmts(
                    mv_table, record_prefix="OLD"
                ) + branch_ctx._key_spelling_refresh_stmts(mv_table, record_prefix="OLD")

                # PostgreSQL order-sensitive aggregates (approximate SUM/AVG,
                # VAR/STDDEV): recompute the locked group over the UNION ALL in
                # a separate statement (fresh READ COMMITTED snapshot).
                rec_new_b = branch_ctx._pgmy_native_recompute_stmt(
                    mv_table, branch_ctx._group_match_predicate_tier1(mv_table, "NEW")
                )
                rec_old_b = branch_ctx._pgmy_native_recompute_stmt(
                    mv_table, branch_ctx._group_match_predicate_tier1(mv_table, "OLD")
                )
                if rec_new_b and rec_old_b:
                    plus_b = [*plus_b, rec_new_b]
                    minus_del_b = [*minus_del_b, rec_old_b]

                ins_all.extend(branch_ctx._apply_where_guard_to_stmt(s, w_new_b) for s in plus_b)
                del_all.extend(branch_ctx._apply_where_guard_to_stmt(s, w_old_b) for s in minus_del_b)
                upd_old_all.extend(branch_ctx._apply_where_guard_to_stmt(s, w_old_b) for s in minus_upd_b)
                upd_new_all.extend(branch_ctx._apply_where_guard_to_stmt(s, w_new_b) for s in plus_b)
                if del_zero_b:
                    cleanup_all.append(branch_ctx._apply_where_guard_to_stmt(del_zero_b, w_old_b))
                if rec_new_b and rec_old_b:
                    # After the OLD group's cleanup, as in the single-table path.
                    cleanup_all.append(branch_ctx._apply_where_guard_to_stmt(rec_old_b, w_old_b))
                refresh_grp_all.extend(
                    branch_ctx._apply_where_guard_to_stmt(s, w_old_b) for s in refresh_grp_b
                )

            # Run SQLite group-key representative refreshes after ALL branches
            # for base_t have decremented/deleted empty rows so a multi-branch
            # table delete never refreshes an about-to-be-deleted row.
            del_all.extend(refresh_grp_all)
            cleanup_all.extend(refresh_grp_all)

            trunc_stmts = [f"DELETE FROM {mv_table};", initial_populate_sql]
            pg_bodies: Dict[str, Optional[str]] = {"INSERT": None, "UPDATE": None, "DELETE": None}
            pg_bracket: Optional[PgStatementBracket] = None
            if self.dialect == Dialect.POSTGRES:
                assert pg_spec is not None and pg_reconcile_fn is not None
                pg_bodies.update(self._pg_aggregate_bodies(pg_spec, pg_sources, base_t=base_t))
                stg_tbl, stg_cols = pg_stg_info[base_t]
                staged_sel = self._pg_staged_rows_select(stg_tbl)
                for src in pg_sources:
                    pg_reconcile_sources.append(
                        PgDeltaSource(
                            from_sql=lambda _signed, s=staged_sel: f"(\n        {s}\n        ) AS __mv_d",
                            sign=src.sign,
                            where=src.where,
                            keys=src.keys,
                            values=src.values,
                            extras=src.extras,
                        )
                    )
                src_bit = (1 << ref_idx) if ref_idx < 60 else ((1 << 60) | (1 << 61))
                pg_bracket = PgStatementBracket(
                    lock_table=mv_table,
                    source_bit=src_bit,
                    reconcile_fn=pg_reconcile_fn,
                    stage_sqls=self._pg_stage_sqls_for_table(base_t, stg_tbl, stg_cols),
                    trunc_cleanup_sql=pg_trunc_cleanup,
                )
            t_ddls, t_ns, f_ns = self._emit_dialect_triggers_for_table(
                view_name=view_name,
                base_t=base_t,
                ins_stmts=ins_all,
                del_stmts=del_all,
                upd_old_stmts=upd_old_all,
                upd_new_stmts=upd_new_all,
                upd_cleanup_old_stmts=cleanup_all,
                trunc_stmts=trunc_stmts,
                pg_ai_body=pg_bodies["INSERT"],
                pg_ad_body=pg_bodies["DELETE"],
                pg_au_body=pg_bodies["UPDATE"],
                pg_bracket=pg_bracket,
            )
            trigger_ddls.extend(t_ddls)
            trig_names.extend(t_ns)
            fn_names.extend(f_ns)

        if self.dialect == Dialect.POSTGRES and pg_spec is not None and pg_reconcile_fn is not None:
            reconcile_body = self._pg_aggregate_body(
                pg_spec, pg_reconcile_sources, "UPDATE", force_recompute_extremes=True
            )
            reconcile_ddl = self._pg_reconcile_fn_ddl(
                pg_reconcile_fn, mv_table, [st for st, _ in pg_stg_info.values()], reconcile_body
            )
            trigger_ddls = [reconcile_ddl, *trigger_ddls]
            fn_names = [pg_reconcile_fn, *fn_names]

        inc_spec = IncrementalBackfillSpec(
            mode="offset_batch",
            chunk_sql_templates=[initial_populate_sql],
        )
        return MaterializedViewPlan(
            dialect=self.dialect,
            strategy=self.strategy,
            view_spec=self.view,
            backing_table_name=mv_table,
            backing_table_ddl=backing_table_ddl,
            auxiliary_table_ddls=aux_ddls,
            auxiliary_table_names=aux_names,
            index_ddls=index_ddls,
            initial_populate_sqls=[initial_populate_sql],
            trigger_ddls=trigger_ddls,
            readonly_trigger_ddls=ro_trigs,
            user_columns=user_columns,
            reader_view_ddl=reader_view_ddl,
            incremental_backfill_spec=inc_spec,
            trigger_names=ro_trig_names + trig_names,
            function_names=ro_fn_names + fn_names,
            limitations=self.limitations,
            object_prefix=self.object_prefix,
            db_view_name=self.db_view_name,
            index_names=index_names,
            user_indexes=list(self.user_indexes),
        )

