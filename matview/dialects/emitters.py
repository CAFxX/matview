"""Unified dialect trigger, readonly view, and incremental backfill emitters."""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from .._host import MixinHost
from ..bound_sql import CHUNK_LOWER, CHUNK_UPPER, BoundSQL, bound_sql
from .templates import SCRIPT_CHUNK_BOUNDS
from ..engines import (
    Dialect,
    EngineSubdialect,
    MaintenanceStrategy,
    _sqlglot_dialect,
)
from ..logical_ir import (
    IncrementalBackfillSpec,
    MaterializedViewPlan,
    SessionPin,
    TableSchema,
)
from ..nondeterminism import is_timestamp
from ..sql_frontend import (
    _ast_table_expr,
    _is_word_or_ident_token,
    _tokenize_sql,
    _unquote_ident,
    build_create_view_sql,
    parse_sql_ast,
)
from .templates import render_procedural_sql



def _build_backing_col_map(
    compound_reader_exprs: Mapping[str, str],
    work_items: Sequence[Any],
    dialect: Dialect,
) -> Dict[str, str]:
    stored_work_aliases_lower = {it.alias.lower() for it in work_items if it.alias}
    sg_d = _sqlglot_dialect(dialect)
    out: Dict[str, str] = {}
    for u_col, item_sql in compound_reader_exprs.items():
        if item_sql == u_col:
            continue
        toks = _tokenize_sql(item_sql, read=sg_d)
        has_mv_elem = any(
            t.token_type != SQLGlotTokenType.STRING and t.text.startswith("__mv_elem_")
            for t in toks
        )
        if not (has_mv_elem or u_col.lower() not in stored_work_aliases_lower):
            continue
        depth = 0
        as_start: Optional[int] = None
        for idx, tok in enumerate(toks):
            if tok.token_type == SQLGlotTokenType.L_PAREN:
                depth += 1
            elif tok.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                depth -= 1
            elif (
                depth == 0
                and tok.token_type == SQLGlotTokenType.ALIAS
                and idx == len(toks) - 2
                and _is_word_or_ident_token(toks[idx + 1])
            ):
                as_start = tok.start
        out[u_col] = item_sql[:as_start].rstrip() if as_start is not None else item_sql
    return out


def mysql_read_committed_guard_sql(mysql_major: int) -> str:
    """The trigger-body prologue rejecting READ COMMITTED DML on MySQL (see
    ``DialectEmitMixin._mysql_cross_source_join_guard``)."""
    isolation_var = "@@transaction_isolation" if mysql_major >= 8 else "@@tx_isolation"
    return (
        f"IF UPPER({isolation_var}) = 'READ-COMMITTED' THEN\n"
        "    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = "
        "'matview multi-source view maintenance requires REPEATABLE READ or SERIALIZABLE on MySQL';\n"
        "END IF;"
    )


def _cte_bodies(node: sqlglot_exp.Expr, ctes: Dict[str, sqlglot_exp.Expr]) -> Dict[str, sqlglot_exp.Expr]:
    """``ctes`` extended with the common table expressions ``node`` defines."""
    defined = node.args.get("with_") if isinstance(node, sqlglot_exp.Query) else None
    if defined is None:
        return ctes
    out = dict(ctes)
    for cte in defined.expressions:
        out[cte.alias_or_name.lower()] = cte.this
    return out


def _table_occurrences(node: sqlglot_exp.Expr, ctes: Dict[str, sqlglot_exp.Expr], depth: int = 0) -> int:
    """Base-table occurrences read by ``node``; a CTE reference counts the
    occurrences of the CTE's body (a recursive CTE counts as two)."""
    if depth > 32:
        return 2
    ctes = _cte_bodies(node, ctes)
    count = 0
    for table in node.find_all(sqlglot_exp.Table):
        if not table.name:
            continue
        ancestor = table.parent
        inside_with = False
        while ancestor is not None and ancestor is not node:
            if isinstance(ancestor, sqlglot_exp.With):
                inside_with = True
                break
            ancestor = ancestor.parent
        if inside_with:
            continue
        body = ctes.get(table.name.lower()) if not table.db else None
        count += 1 if body is None else _table_occurrences(body, ctes, depth + 1)
    return count


def _has_multi_source_scope(node: sqlglot_exp.Expr, ctes: Dict[str, sqlglot_exp.Expr]) -> bool:
    """True when one SELECT scope of ``node`` reads two or more base-table
    occurrences (a join, a self-join, a subquery over another table, a CTE
    join). Set-operation branches are separate scopes, and a SELECT that reads
    nothing but its single derived-table or CTE source is judged by that body."""
    ctes = _cte_bodies(node, ctes)
    if isinstance(node, sqlglot_exp.Subquery):
        return _has_multi_source_scope(node.this, ctes)
    if isinstance(node, sqlglot_exp.SetOperation):
        return _has_multi_source_scope(node.this, ctes) or _has_multi_source_scope(node.expression, ctes)
    total = _table_occurrences(node, ctes)
    source = node.args.get("from_") if isinstance(node, sqlglot_exp.Select) else None
    if source is not None and not node.args.get("joins"):
        inner = source.this
        if total == _table_occurrences(inner, ctes):
            if isinstance(inner, sqlglot_exp.Subquery):
                return _has_multi_source_scope(inner.this, ctes)
            if isinstance(inner, sqlglot_exp.Table) and not inner.db and inner.name.lower() in ctes:
                return _has_multi_source_scope(ctes[inner.name.lower()], ctes)
    return total > 1


# The error of a write from a connection with recursive_triggers OFF (SQLite's REPLACE conflict resolution then
# deletes rows without firing the DELETE triggers). A trigger's RAISE takes a literal that the formatted SQL cannot
# break, so it stays within the 100-column layout (the view and its tables cannot be named: the probe is per view).
_SQLITE_WRITER_REFUSAL = "matview: write refused: PRAGMA recursive_triggers = ON is required (REPLACE conflicts)"


class DialectEmitMixin(MixinHost):
    @property
    def _mysql_reader_reads_derived_store(self) -> bool:
        """Whether the MySQL reader view reads its store through a derived table.

        The reader view must refuse INSERT/UPDATE/DELETE/REPLACE (1471/1288)
        yet let the optimizer reach the store's indexes. `ALGORITHM = TEMPTABLE`
        refuses writes but materializes the whole store for every query the
        optimizer cannot push a predicate into (a join on the view, ORDER BY ..
        LIMIT, count, MAX: measured 100x slower at 200k rows on MySQL 8.4).
        `SELECT .. FROM (SELECT * FROM store) AS store` is merged (index access)
        and a MySQL view over a derived table is neither updatable nor
        insertable: the same refusals on MySQL 8.4, 9.7 and 26.10. MariaDB keeps
        TEMPTABLE: its optimizer skips the updatability check for a UPDATE that
        becomes a multi-table update (WHERE .. IN (subquery), JOIN) on every
        merged non-updatable view, and 11.8 and 12.3 crash (signal 11) on a
        multi-table UPDATE whose target is a view over a derived table.
        """
        return not self.engine_version.is_mariadb

    def _build_readonly_view_and_triggers(
        self,
        view_name: str,
        mv_table: str,
        user_columns: Sequence[str],
        select_exprs_override: Optional[Sequence[str]] = None,
        extra_where_filter: Optional[str] = None,
        repeat_count_col: Optional[str] = None,
    ) -> Tuple[str, List[str], List[str], List[str]]:
        db_view = self.db_view_name
        log_vname = self.logical_view_name
        p = self.object_prefix if self.object_prefix else "__matview_"
        sg_d = _sqlglot_dialect(self.dialect)
        q_db_view = _ast_table_expr(db_view, self.dialect, allow_qualified=False).sql(dialect=sg_d)
        user_cols_lower = {c.lower() for c in user_columns}
        proj_exprs = (
            [self._q(ex) if ex.lower() in user_cols_lower else ex for ex in select_exprs_override]
            if select_exprs_override
            else [self._q(c) for c in user_columns]
        )

        if repeat_count_col:
            q_mv_table = _ast_table_expr(mv_table, self.dialect, allow_qualified=False).sql(dialect=sg_d)
            q_rep = self._q(repeat_count_col)
            qual_proj = (
                [
                    f"{q_mv_table}.{self._q(ex)}" if ex.lower() in user_cols_lower else ex
                    for ex in select_exprs_override
                ]
                if select_exprs_override
                else [f"{q_mv_table}.{self._q(c)}" for c in user_columns]
            )
            proj_csv = ", ".join(qual_proj)
            base_where = (
                f"({extra_where_filter}) AND {q_mv_table}.{q_rep} > 0"
                if extra_where_filter
                else f"{q_mv_table}.{q_rep} > 0"
            )
            if self.dialect == Dialect.POSTGRES:
                reader_view_ddl = (
                    f"CREATE VIEW {q_db_view} AS\n"
                    f"SELECT {proj_csv}\n"
                    f"FROM {q_mv_table}\n"
                    f"CROSS JOIN LATERAL generate_series(1, {q_mv_table}.{q_rep}) AS __mv_rep(__mv_n)\n"
                    f"WHERE {base_where};"
                )
            elif self.dialect == Dialect.MYSQL:
                if self._mysql_reader_reads_derived_store:
                    create_head, source, guard = "CREATE VIEW", f"(SELECT * FROM {q_mv_table}) AS {q_mv_table}", ""
                else:
                    create_head, source, guard = "CREATE ALGORITHM = TEMPTABLE VIEW", q_mv_table, " AND EXISTS (SELECT 1)"
                reader_view_ddl = (
                    f"{create_head} {q_db_view} AS\n"
                    f"WITH RECURSIVE __mv_bits(__mv_b) AS (\n"
                    f"    SELECT 0 UNION ALL SELECT 1\n"
                    f"), __mv_seq(__mv_n, __mv_max) AS (\n"
                    f"    SELECT CAST(1 AS SIGNED), COALESCE(MAX({q_rep}), 0) FROM {q_mv_table}\n"
                    f"    UNION ALL\n"
                    f"    SELECT __mv_seq.__mv_n * 2 + __mv_bits.__mv_b, __mv_seq.__mv_max\n"
                    f"    FROM __mv_seq\n"
                    f"    CROSS JOIN __mv_bits\n"
                    f"    WHERE __mv_seq.__mv_n * 2 + __mv_bits.__mv_b <= __mv_seq.__mv_max\n"
                    f")\n"
                    f"SELECT {proj_csv}\n"
                    f"FROM {source}\n"
                    f"JOIN __mv_seq ON __mv_seq.__mv_n <= {q_mv_table}.{q_rep}\n"
                    f"WHERE {base_where}{guard};"
                )
                return reader_view_ddl, [], [], []
            else:
                reader_view_ddl = (
                    f"CREATE VIEW {q_db_view} AS\n"
                    f"WITH RECURSIVE __mv_bits(__mv_b) AS (\n"
                    f"    SELECT 0 UNION ALL SELECT 1\n"
                    f"), __mv_seq(__mv_n, __mv_max) AS (\n"
                    f"    SELECT 1, COALESCE(MAX({q_rep}), 0) FROM {q_mv_table}\n"
                    f"    UNION ALL\n"
                    f"    SELECT __mv_seq.__mv_n * 2 + __mv_bits.__mv_b, __mv_seq.__mv_max\n"
                    f"    FROM __mv_seq\n"
                    f"    CROSS JOIN __mv_bits\n"
                    f"    WHERE __mv_seq.__mv_n * 2 + __mv_bits.__mv_b <= __mv_seq.__mv_max\n"
                    f")\n"
                    f"SELECT {proj_csv}\n"
                    f"FROM {q_mv_table}\n"
                    f"JOIN __mv_seq ON __mv_seq.__mv_n <= {q_mv_table}.{q_rep}\n"
                    f"WHERE {base_where};"
                )
        elif self.dialect == Dialect.MYSQL:
            derived = self._mysql_reader_reads_derived_store
            where_cond = extra_where_filter
            if not derived:
                where_cond = (
                    f"({extra_where_filter}) AND EXISTS (SELECT 1)" if extra_where_filter else "EXISTS (SELECT 1)"
                )
            reader_view_ddl = build_create_view_sql(
                db_view,
                mv_table,
                proj_exprs,
                where_sql=where_cond,
                dialect=self.dialect,
                algorithm=None if derived else "TEMPTABLE",
                derived_source=derived,
                allow_qualified_view=False,
            )
            return reader_view_ddl, [], [], []
        else:
            reader_view_ddl = build_create_view_sql(
                db_view,
                mv_table,
                proj_exprs,
                where_sql=extra_where_filter,
                dialect=self.dialect,
                allow_qualified_view=False,
            )

        if self.dialect == Dialect.SQLITE:
            ro_trigs: List[str] = []
            ro_names: List[str] = []
            for op, suf in (("INSERT", "ins"), ("UPDATE", "upd"), ("DELETE", "del")):
                t_name = self._bounded_ident(f"{p}trg_", log_vname, f"__ro_{suf}")
                ro_names.append(t_name)
                ro_trigs.append(
                    render_procedural_sql(
                        "ro_trigger_sqlite",
                        trg_name=self._q(t_name),
                        op=op,
                        db_view=q_db_view,
                        raw_db_view=db_view.replace("'", "''"),
                    )
                )
            return reader_view_ddl, ro_trigs, ro_names, []

        # PostgreSQL: INSTEAD OF trigger on view
        fn_ro = self._bounded_ident(f"{p}fn_readonly_", log_vname)
        t_ro = self._bounded_ident(f"{p}trg_", log_vname, "__readonly")
        fn_ddl = render_procedural_sql("ro_function_pg", fn_name=self._q(fn_ro))
        t_ddl = render_procedural_sql(
            "ro_trigger_pg",
            trg_name=self._q(t_ro),
            db_view=q_db_view,
            fn_name=self._q(fn_ro),
        )
        return reader_view_ddl, [fn_ddl, t_ddl], [t_ro], [fn_ro]

    def _pk_range_clauses(
        self, from_sql: str, q_pk: str, q_pk_ref: str, where_clause: Optional[str], script: bool
    ) -> Tuple[BoundSQL, BoundSQL]:
        """``FROM`` and ``WHERE`` of a pk-range backfill chunk. The standalone
        SQLite script folds every range in one statement, by joining its
        recursive CTE of ranges (``q_pk_ref`` is the qualified pk)."""
        joins_ranges = script and self.dialect == Dialect.SQLITE
        pk = q_pk_ref if joins_ranges else q_pk
        in_range = bound_sql(f"({pk} > ", CHUNK_LOWER, f" AND {pk} <= ", CHUNK_UPPER, ")")
        from_part = bound_sql(f"__mv_batches AS __mv_b JOIN {from_sql} ON ", in_range) if joins_ranges else bound_sql(from_sql)
        where_part = bound_sql(f"({where_clause}) AND ", in_range) if where_clause else in_range
        return from_part, where_part

    def _pk_range_backfill_spec(
        self,
        pk_column: str,
        chunk: Callable[[bool], BoundSQL],
        follow_ups: Sequence[BoundSQL] = (),
        script_follow_ups: Sequence[str] = (),
    ) -> IncrementalBackfillSpec:
        """``chunk(script)`` builds the fold of one pk range, for a driver or
        for the standalone script (whose variables replace the bounds)."""
        script = (chunk(True).substitute(*SCRIPT_CHUNK_BOUNDS[self.dialect]), *script_follow_ups)
        return IncrementalBackfillSpec(
            mode="pk_range_fold",
            pk_column=pk_column,
            chunk_sql_templates=[chunk(False), *follow_ups],
            script_chunk_sqls=[s.strip().rstrip(";") for s in script],
        )

    def _build_dialect_incremental_populate_sqls(self, raw_plan: MaterializedViewPlan) -> List[str]:
        spec = raw_plan.incremental_backfill_spec
        b_size = self.batch_size
        if spec is None:
            return list(raw_plan.initial_populate_sqls)

        # Case 1: PK / rowid range folding (`pk_range_fold`)
        if spec.mode == "pk_range_fold" and spec.pk_column and spec.script_chunk_sqls:
            q_base_t = self._q_source(raw_plan.view_spec.base_table)
            q_pk_col = self._quote_pk_range_col(spec.pk_column)
            if self.dialect == Dialect.SQLITE:
                return [
                    render_procedural_sql(
                        "backfill_pk_sqlite",
                        q_pk_col=q_pk_col,
                        q_base_t=q_base_t,
                        batch_size=b_size,
                        joined_tmpl=spec.script_chunk_sqls[0],
                    )
                ]

            chunk = ";\n            ".join(spec.script_chunk_sqls)
            is_global_agg = (
                any(it.is_aggregate for it in raw_plan.view_spec.select_items)
                and not raw_plan.view_spec.group_by_cols
                and not raw_plan.view_spec.has_top_level_distinct
            )
            fallback_populate_sqls = (
                [pop_s.strip().rstrip(";") for pop_s in raw_plan.initial_populate_sqls]
                if is_global_agg
                else []
            )
            if self.dialect == Dialect.POSTGRES:
                return [
                    render_procedural_sql(
                        "backfill_pk_pg",
                        batch_size=b_size,
                        q_pk_col=q_pk_col,
                        q_base_t=q_base_t,
                        pg_chunk=chunk,
                        fallback_populate_sqls=fallback_populate_sqls,
                        q_backing_table=self._q(raw_plan.backing_table_name),
                    )
                ]

            elif self.dialect == Dialect.MYSQL:
                proc_name = self._bounded_ident(f"{self.object_prefix}proc_backfill_", self.logical_view_name)
                return [
                    render_procedural_sql("drop_procedure_mysql", proc_name=proc_name),
                    render_procedural_sql(
                        "backfill_pk_mysql_proc",
                        proc_name=proc_name,
                        batch_size=b_size,
                        q_pk_col=q_pk_col,
                        q_base_t=q_base_t,
                        my_chunk=chunk,
                        fallback_populate_sqls=fallback_populate_sqls,
                        q_backing_table=self._q(raw_plan.backing_table_name),
                    ),
                    render_procedural_sql("call_procedure_mysql", proc_name=proc_name),
                    render_procedural_sql("drop_procedure_mysql", proc_name=proc_name),
                ]

        # Case 2: Group-batch or Offset-batch over `raw_plan.initial_populate_sqls`
        inc_stmts: List[str] = []
        main_pk_cols: List[str] = []
        if raw_plan.strategy == MaintenanceStrategy.ALGEBRAIC_DELTA:
            if self._alg_mode in ("single", "join", "union_all_agg"):
                main_pk_cols = self._tier1_pk_cols()
            elif self._alg_mode == "distinct":
                dist_pks = getattr(self, "_distinct_pk_cols", ())
                main_pk_cols = list(dist_pks) if dist_pks else self._tier1_pk_cols()
            elif self._alg_mode == "setop":
                nnd_pks = getattr(self, "_pg_setop_nnd_pk_cols", ())
                setop_pks = getattr(self, "_setop_pk_cols", ())
                main_pk_cols = list(nnd_pks) if nnd_pks else (list(setop_pks) if setop_pks else ["__mv_pk"])
            elif self._alg_mode == "projection":
                main_pk_cols = self._projection_pk_cols()

        sg_dial = _sqlglot_dialect(self.dialect)
        setop_tok_types = {
            SQLGlotTokenType.UNION,
            SQLGlotTokenType.INTERSECT,
            SQLGlotTokenType.EXCEPT,
        }
        with_tok_type = getattr(SQLGlotTokenType, "WITH", SQLGlotTokenType.SELECT)
        for idx_s, pop_sql in enumerate(raw_plan.initial_populate_sqls):
            clean_pop = pop_sql.strip().rstrip(";")
            pop_toks = _tokenize_sql(clean_pop, read=sg_dial)
            if not pop_toks or pop_toks[0].token_type != SQLGlotTokenType.INSERT:
                inc_stmts.append(pop_sql)
                continue

            sel_tok_idx: Optional[int] = None
            sel_end_idx: int = len(pop_toks)
            sel_end_pos: int = len(clean_pop)
            from_tok_idx: Optional[int] = None
            proj_comma_idxs: List[int] = []
            has_top_setop = False
            p_depth = 0
            for idx_tk, ptk in enumerate(pop_toks):
                tt = ptk.token_type
                if tt in (SQLGlotTokenType.L_PAREN, SQLGlotTokenType.L_BRACKET):
                    p_depth += 1
                elif tt in (SQLGlotTokenType.R_PAREN, SQLGlotTokenType.R_BRACKET) and p_depth > 0:
                    p_depth -= 1
                elif p_depth == 0:
                    if sel_tok_idx is None and tt in (SQLGlotTokenType.SELECT, with_tok_type):
                        sel_tok_idx = idx_tk
                    elif sel_tok_idx is not None:
                        if tt == SQLGlotTokenType.ON and idx_tk + 1 < len(pop_toks):
                            nxt_up = pop_toks[idx_tk + 1].text.upper()
                            if nxt_up in ("CONFLICT", "DUPLICATE"):
                                sel_end_idx = idx_tk
                                sel_end_pos = ptk.start
                                break
                        elif tt in setop_tok_types:
                            has_top_setop = True
                        elif from_tok_idx is None:
                            if tt == SQLGlotTokenType.FROM:
                                from_tok_idx = idx_tk
                            elif tt == SQLGlotTokenType.COMMA:
                                proj_comma_idxs.append(idx_tk)

            if sel_tok_idx is None or has_top_setop:
                inc_stmts.append(pop_sql)
                continue

            # Parse only the short INSERT header (`INSERT INTO tbl (cols) SELECT 1`)
            # instead of parsing a potentially large lowered SELECT body with sqlglot.
            header_sql = clean_pop[: pop_toks[sel_tok_idx].start] + " SELECT 1"
            try:
                pop_ast = parse_sql_ast(header_sql, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                pop_ast = None

            if not isinstance(pop_ast, sqlglot_exp.Insert) or not pop_ast.this:
                inc_stmts.append(pop_sql)
                continue

            target_tbl = (
                pop_ast.this.this.name
                if isinstance(pop_ast.this, sqlglot_exp.Schema)
                else (pop_ast.this.name or str(pop_ast.this))
            )
            cols = [c.name for c in pop_ast.this.expressions] if isinstance(pop_ast.this, sqlglot_exp.Schema) else []
            select_body = clean_pop[pop_toks[sel_tok_idx].start : sel_end_pos].strip()

            aliased_inner = select_body
            is_distinct_sel = (
                sel_tok_idx + 1 < sel_end_idx
                and pop_toks[sel_tok_idx + 1].token_type == SQLGlotTokenType.DISTINCT
            )
            if (
                pop_toks[sel_tok_idx].token_type == SQLGlotTokenType.SELECT
                and not is_distinct_sel
                and from_tok_idx is not None
            ):
                boundaries = [sel_tok_idx, *proj_comma_idxs, from_tok_idx]
                proj_spans: List[Tuple[int, int]] = [
                    (boundaries[i] + 1, boundaries[i + 1])
                    for i in range(len(boundaries) - 1)
                    if boundaries[i] + 1 < boundaries[i + 1]
                ]
                if len(proj_spans) == len(cols):
                    from_and_rest = clean_pop[pop_toks[from_tok_idx].start : sel_end_pos].strip()
                    aliased_list: List[str] = []
                    for c_name, (sp_lo, sp_hi) in zip(cols, proj_spans):
                        r_proj = clean_pop[pop_toks[sp_lo].start : pop_toks[sp_hi - 1].end + 1].strip()
                        if (
                            sp_hi - sp_lo >= 2
                            and pop_toks[sp_hi - 2].token_type == SQLGlotTokenType.ALIAS
                            and _unquote_ident(pop_toks[sp_hi - 1].text, dialect=self.dialect).lower()
                            == _unquote_ident(c_name, dialect=self.dialect).lower()
                        ):
                            aliased_list.append(r_proj)
                        else:
                            aliased_list.append(f"{r_proj} AS {self._q(c_name)}")
                    aliased_inner = f"SELECT {', '.join(aliased_list)}\n{from_and_rest}"

            is_aux_dist = "__val" in cols and "__ref_cnt" in cols
            tbl_pks = (
                ([*main_pk_cols, "__val"] if is_aux_dist else main_pk_cols)
                if (is_aux_dist or target_tbl == raw_plan.backing_table_name)
                else []
            )
            tbl_pks = [c for c in tbl_pks if c in cols]
            q_cols = [self._q(c) for c in cols]
            q_tbl_pks = [self._q(c) for c in tbl_pks]

            if self.dialect == Dialect.SQLITE:
                upsert_tail = ""
                if tbl_pks:
                    upd_cols = [f"{self._q(c)} = excluded.{self._q(c)}" for c in cols if c not in tbl_pks] or [
                        f"{self._q(tbl_pks[0])} = excluded.{self._q(tbl_pks[0])}"
                    ]
                    upsert_tail = f"\nON CONFLICT ({', '.join(q_tbl_pks)}) DO UPDATE SET {', '.join(upd_cols)}"
                inc_stmts.append(
                    render_procedural_sql(
                        "backfill_offset_sqlite",
                        batch_size=b_size,
                        aliased_inner=aliased_inner,
                        q_target_tbl=self._q(target_tbl),
                        q_cols_csv=", ".join(q_cols),
                        upsert_tail=upsert_tail,
                    )
                )
            elif self.dialect == Dialect.POSTGRES:
                ord_cols = ", ".join(str(k) for k in range(1, len(cols) + 1))
                ord_tail = f"\n        ORDER BY {ord_cols}" if not self.view.has_limit_or_order else f"\n        ORDER BY {ord_cols}"
                if tbl_pks and self.engine_version.supports_pg_merge:
                    non_pk_cols = [c for c in cols if c not in tbl_pks]
                    if non_pk_cols:
                        matched_clause = f"WHEN MATCHED THEN\n            UPDATE SET {', '.join(f'{self._q(c)} = __mv_src.{self._q(c)}' for c in non_pk_cols)}"
                    else:
                        matched_clause = "WHEN MATCHED THEN DO NOTHING"
                    use_nnd_merge = (
                        self._pg_use_native_nnd_key()
                        or bool(getattr(self, "_pg_setop_uses_nnd", False))
                        or bool(getattr(self, "_distinct_uses_pg_nnd", False))
                    )
                    inc_stmts.append(
                        render_procedural_sql(
                            "backfill_offset_pg",
                            use_merge=True,
                            batch_size=b_size,
                            q_target_tbl=self._q(target_tbl),
                            q_cols_csv=", ".join(q_cols),
                            aliased_inner=aliased_inner,
                            ord_tail=ord_tail,
                            merge_on_csv=" AND ".join(
                                (
                                    self._pg_nnd_key_eq(
                                        f"__mv_dst.{self._q(c)}",
                                        self._pg_cast_if_array_expr(
                                            f"__mv_src.{self._q(c)}", c, stored_col=None if is_aux_dist else c
                                        ),
                                    )
                                    if use_nnd_merge
                                    else f"__mv_dst.{self._q(c)} = __mv_src.{self._q(c)}"
                                )
                                for c in tbl_pks
                            ),
                            matched_clause=matched_clause,
                            merge_vals_csv=", ".join(f"__mv_src.{self._q(c)}" for c in cols),
                        )
                    )
                else:
                    upsert_tail = ""
                    if tbl_pks:
                        upd_cols = [f"{self._q(c)} = excluded.{self._q(c)}" for c in cols if c not in tbl_pks] or [
                            f"{self._q(tbl_pks[0])} = excluded.{self._q(tbl_pks[0])}"
                        ]
                        upsert_tail = f"\n        ON CONFLICT ({', '.join(q_tbl_pks)}) DO UPDATE SET {', '.join(upd_cols)}"
                    inc_stmts.append(
                        render_procedural_sql(
                            "backfill_offset_pg",
                            use_merge=False,
                            batch_size=b_size,
                            q_target_tbl=self._q(target_tbl),
                            q_cols_csv=", ".join(q_cols),
                            aliased_inner=aliased_inner,
                            ord_tail=ord_tail,
                            upsert_tail=upsert_tail,
                        )
                    )
            elif self.dialect == Dialect.MYSQL:
                upsert_tail = ""
                if tbl_pks:
                    if self.engine_version.supports_mysql_row_alias_upsert:
                        upd_cols = [f"{self._q(c)} = __mv_init.{self._q(c)}" for c in cols if c not in tbl_pks] or [
                            f"{self._q(tbl_pks[0])} = __mv_init.{self._q(tbl_pks[0])}"
                        ]
                    else:
                        upd_cols = [f"{self._q(c)} = VALUES({self._q(c)})" for c in cols if c not in tbl_pks] or [
                            f"{self._q(tbl_pks[0])} = VALUES({self._q(tbl_pks[0])})"
                        ]
                    upsert_tail = f"\n        ON DUPLICATE KEY UPDATE {', '.join(upd_cols)}"
                ord_cols = ", ".join(str(k) for k in range(1, len(cols) + 1))
                ord_tail = f"\n        ORDER BY {ord_cols}"
                proc_name = self._bounded_ident(f"{self.object_prefix}proc_backfill_", self.logical_view_name, f"_{idx_s}")
                inc_stmts.extend([
                    render_procedural_sql("drop_procedure_mysql", proc_name=proc_name),
                    render_procedural_sql(
                        "backfill_offset_mysql_proc",
                        proc_name=proc_name,
                        batch_size=b_size,
                        q_target_tbl=self._q(target_tbl),
                        q_cols_csv=", ".join(q_cols),
                        aliased_inner=aliased_inner,
                        ord_tail=ord_tail,
                        upsert_tail=upsert_tail,
                    ),
                    render_procedural_sql("call_procedure_mysql", proc_name=proc_name),
                    render_procedural_sql("drop_procedure_mysql", proc_name=proc_name),
                ])
        return inc_stmts


    @staticmethod
    def _mariadb_row_keys(t_schema: Any) -> Tuple[Optional[List[str]], List[List[str]], bool]:
        """Classify keys on a MariaDB base table for the ignored-update guard.

        Returns ``(nonnull_key, nullable_uniques, has_nonkey_skip)``:
        - ``nonnull_key``: primary key or an all-NOT NULL UNIQUE key (uniquely
          identifies every row; O(1) keyed count-zero check in ``AFTER UPDATE``
          suffices).
        - ``nullable_uniques``: all UNIQUE keys with at least one nullable
          column (empty when ``nonnull_key`` is present).
        - ``has_nonkey_skip``: whether the table participates in a foreign key
          constraint (outgoing or incoming) or is partitioned, both of which
          can cause MariaDB's ``UPDATE IGNORE`` to skip a row (FK violation or
          ``ER_NO_PARTITION_FOR_GIVEN_VALUE``) while still firing
          ``AFTER UPDATE``, even without a duplicate unique key.
        """
        pk = list(t_schema.effective_pk_columns())
        if pk:
            return pk, [], False
        cols_by_low = {c.lower(): c_def for c, c_def in t_schema.columns.items()}
        uniques: List[List[str]] = []
        for idx in t_schema.indexes:
            if not (idx.unique and not idx.where_clause and idx.columns):
                continue
            resolved: List[str] = []
            for c in idx.columns:
                c_def = cols_by_low.get(c.lower())
                if c_def is None:
                    resolved = []
                    break
                resolved.append(c_def.name)
            if resolved:
                uniques.append(resolved)
        for cols in uniques:
            if all(cols_by_low[c.lower()].not_null for c in cols):
                return cols, [], False
        has_nonkey_skip = bool(
            getattr(t_schema, "has_foreign_keys", False)
            or getattr(t_schema, "fk_cascade_actions", ())
            or getattr(t_schema, "is_partitioned", False)
        )
        return None, uniques, has_nonkey_skip

    def _identical_row_values_sql(
        self,
        old: str,
        new: str,
        is_nullable: bool,
        col_type: Optional[str] = None,
        *,
        expression: bool = False,
    ) -> str:
        """True only when the OLD and NEW values are identical, not merely equal.

        ``expression`` (SQLite): the operands are expressions, not column
        references, and may carry an explicit ``COLLATE`` (``name COLLATE
        NOCASE``) that takes precedence over the ``COLLATE BINARY`` below, so
        the stored bytes are compared as well.

        Equality is not identity: under a case-insensitive or PAD SPACE
        collation 'ab' = 'AB ' holds, yet the view returns the new value.
        A guard that treats such an UPDATE as a no-op leaves the old value
        stored, so the comparison must be by value representation.
        """
        if self.dialect == Dialect.POSTGRES:
            # PostgreSQL row triggers are being replaced by statement-level
            # maintenance (bulk stage 2); keep their existing comparison.
            return self._null_safe_eq(old, new, is_nullable=is_nullable)
        if self.dialect == Dialect.MYSQL:
            if col_type:
                dt_head = col_type.strip().upper().split("(", 1)[0].split()[0]
                if dt_head in ("TIMESTAMP", "DATETIME", "TIME", "DATE", "YEAR"):
                    # Temporal columns have no collation or trailing-space padding,
                    # so `<=>` is exact representation identity. Omitting
                    # `CAST(... AS BINARY)` also avoids a MariaDB optimizer
                    # constant-propagation bug where combining `c.ts <=> OLD.ts`
                    # with `CAST(c.ts AS BINARY) <=> CAST(OLD.ts AS BINARY)` drops
                    # fractional seconds on TIMESTAMP(n) and evaluates to FALSE.
                    return f"({self._operand(old)} <=> {self._operand(new)})"
            # CAST(... AS BINARY) prints a FLOAT with about 6 significant
            # digits, so two different FLOAT values (0.8 and 0.8 * 1.0000001)
            # print alike: also require the values themselves to be equal
            # (measured natively, MySQL 9.7 / MariaDB 11.8: the UPDATE was
            # skipped and the view kept the old value).
            return f"(CAST({old} AS BINARY) <=> CAST({new} AS BINARY) AND {self._operand(old)} <=> {self._operand(new)})"
        # SQLite: IS compares with the column's collation (NOCASE, RTRIM), so
        # force BINARY. 3 IS 3.0 is true, but a column without affinity (BLOB
        # or no declared type) can change INTEGER 3 to REAL 3.0, which changes
        # the storage class of SUM and of every value the view returns; only a
        # change of neither value nor storage class may skip maintenance.
        # REAL -0.0 IS 0.0 is true with matching typeof('real') yet the stored
        # sign differs, so a REAL zero is never treated as unchanged.
        eq = f"{old} IS {new} COLLATE BINARY" if is_nullable else f"{old} = {new} COLLATE BINARY"
        same_bytes = f" AND CAST({old} AS BLOB) IS CAST({new} AS BLOB)" if expression else ""
        return f"({eq}{same_bytes} AND typeof({old}) = typeof({new}) AND NOT (typeof({old}) = 'real' AND {old} = 0.0))"

    def _sqlite_full_rebuild_stmts(
        self,
        backing_table: str,
        auxiliary_table_names: Sequence[str],
        auxiliary_table_ddls: Sequence[str],
        populate_sqls: Sequence[str],
    ) -> List[str]:
        """Statements that reset every table the plan maintains and repopulate
        them from the base tables with the plan's own (full, not incremental)
        population statements -- the same sequence ``repair_view`` runs."""
        stmts = [f"DELETE FROM {aux_t};" for aux_t in auxiliary_table_names]
        for aux_ddl in auxiliary_table_ddls:
            # Seed rows of an auxiliary table (its CREATE statements are not re-run).
            try:
                aux_ast = parse_sql_ast(aux_ddl.strip().rstrip(";"), dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                aux_ast = None
            if isinstance(aux_ast, sqlglot_exp.Insert):
                stmts.append(aux_ddl.strip().rstrip(";") + ";")
        stmts.append(f"DELETE FROM {backing_table};")
        stmts.extend(pop_s.strip().rstrip(";") + ";" for pop_s in populate_sqls)
        return stmts

    def _assert_sqlite_trigger_body_statements(self, stmts: Sequence[str]) -> None:
        """Fail closed unless every statement is one INSERT/UPDATE/DELETE that
        SQLite accepts in a trigger body (SQLite rejects a statement-level
        ``WITH`` prefix there)."""
        sg_dial = _sqlglot_dialect(self.dialect)
        for stmt in stmts:
            try:
                parsed = sqlglot.parse(stmt, read=sg_dial)
            except sqlglot.errors.SqlglotError:
                # SQL sqlglot cannot parse (an engine-specific function): only a
                # leading WITH is rejected, so check the statement's first token.
                toks = sqlglot.Dialect.get_or_raise(sg_dial).tokenize(stmt)
                if not toks or toks[0].token_type not in (
                    SQLGlotTokenType.INSERT, SQLGlotTokenType.UPDATE, SQLGlotTokenType.DELETE
                ):
                    raise AssertionError(f"not a SQLite trigger-body statement: {stmt!r}")
                continue
            nodes = [n for n in parsed if n is not None]
            if (
                len(nodes) != 1
                or not isinstance(nodes[0], (sqlglot_exp.Insert, sqlglot_exp.Update, sqlglot_exp.Delete))
                or nodes[0].args.get("with") is not None
                or nodes[0].args.get("with_") is not None
            ):
                raise AssertionError(f"not a SQLite trigger-body statement: {stmt!r}")

    def _mysql_cross_source_join_guard(self) -> Optional[str]:
        """Fail closed for MySQL cross-source maintenance under READ COMMITTED.

        Under InnoDB READ COMMITTED a row trigger's read of another table
        occurrence of the same SELECT scope (a join partner, an EXISTS / IN /
        scalar subquery, a self-join) does not wait for a concurrent writer's
        uncommitted row there: two writers that each insert one side of a
        matching pair both miss the other and both commit, leaving the
        materialized view without the pair (reproduced natively on MySQL 8.4
        for joins, self-joins, EXISTS / IN semi-joins and CTE joins). Set
        operations whose every branch reads a single table occurrence are
        maintained per branch and are not guarded. MariaDB 10.11 and 11.8
        make the second writer wait in every measured shape, so the guard is
        MySQL-only.
        """
        if self.dialect != Dialect.MYSQL or self.engine_version.subdialect != EngineSubdialect.MYSQL:
            return None
        multi_source = len(self.view.joins) > 1 or _has_multi_source_scope(
            parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect), {}
        )
        if not multi_source:
            return None
        return mysql_read_committed_guard_sql(self.engine_version.major)

    @staticmethod
    def _sqlite_index_entry_columns(entry: str, ts: TableSchema) -> List[str]:
        """Table columns an index key entry reads: a plain column is itself, an
        expression (``y + 0``, ``abs(y)``, ``x COLLATE NOCASE``) is the columns
        it references. An entry that does not parse may read any column."""
        by_lower = {name.lower(): name for name in ts.columns}
        if entry.lower() in by_lower:
            return [by_lower[entry.lower()]]
        try:
            node = parse_sql_ast(entry, dialect=Dialect.SQLITE)
        except sqlglot.errors.SqlglotError:
            return list(ts.columns)
        return [by_lower[c.name.lower()] for c in node.find_all(sqlglot_exp.Column) if c.name.lower() in by_lower]

    def _sqlite_unique_key_columns(self, ts: TableSchema) -> Optional[List[str]]:
        """Columns whose UPDATE can make a UNIQUE or PRIMARY KEY constraint
        conflict with another row, and so make ``UPDATE OR REPLACE`` (or a
        ``ON CONFLICT REPLACE`` constraint) delete that row: the primary key,
        every column a unique index key or its ``WHERE`` reads. ``None`` when
        that set is not decidable (a generated column takes part, or a partial
        index predicate does not parse): the caller must then assume any column."""
        by_lower = {name.lower(): name for name in ts.columns}
        cols = [c.name for c in ts.columns.values() if c.primary_key] + list(ts.pk_columns)
        for ix in ts.indexes:
            if not ix.unique:
                continue
            cols += [col for entry in ix.columns for col in self._sqlite_index_entry_columns(entry, ts)]
            if ix.where_clause:
                try:
                    where = parse_sql_ast(ix.where_clause, dialect=Dialect.SQLITE)
                except sqlglot.errors.SqlglotError:
                    return None
                cols += [by_lower[c.name.lower()] for c in where.find_all(sqlglot_exp.Column) if c.name.lower() in by_lower]
        unique_cols = list(dict.fromkeys(by_lower.get(c.lower(), c) for c in cols))
        if any(ts.columns[c].generated for c in unique_cols if c in ts.columns):
            return None
        return unique_cols

    def _sqlite_writer_probe_table(self) -> str:
        """Name of the view's always-empty SQLite writer-probe table."""
        p = self.object_prefix if self.object_prefix else "__matview_"
        return self._bounded_ident(f"{p}wp_", self.logical_view_name, "")

    def _sqlite_writer_probe_statements(self) -> Tuple[str, str, str, str]:
        """``(table, table DDL, trigger name, trigger DDL)`` of the SQLite
        writer probe that the source-table ``BEFORE INSERT/UPDATE`` guards use
        to refuse a connection with ``recursive_triggers`` OFF.

        The probe reads no pragma: ``pragma_recursive_triggers`` is a virtual
        table that SQLite refuses inside a trigger on a connection with
        ``trusted_schema`` OFF (the ``sqlite3`` shell default). Instead a guard
        inserts the sentinel row 0 into the (always empty) probe table. Its
        ``BEFORE INSERT`` trigger inserts the sentinel row 1, which fires the
        same trigger again only when recursive_triggers is ON (SQLite never
        re-enters a trigger already on the stack otherwise); the nested firing
        and the outer one both end in ``RAISE(IGNORE)``, so with the setting ON
        nothing is ever stored and no write happens. With it OFF row 1 is
        stored, the outer firing sees it and aborts the statement (which rolls
        row 1 back). Neither a virtual table nor a function is involved.
        """
        p = self.object_prefix if self.object_prefix else "__matview_"
        table = self._sqlite_writer_probe_table()
        trigger = self._bounded_ident(f"{p}trg_", self.logical_view_name, "_bp")
        table_ddl = f"CREATE TABLE {self._q(table)} (probe_key INTEGER PRIMARY KEY);"
        trigger_ddl = render_procedural_sql(
            "trigger_sqlite_recursion_probe",
            trg_name=trigger,
            q_probe_t=self._q(table),
            message_literal=sqlglot_exp.Literal.string(_SQLITE_WRITER_REFUSAL).sql(dialect="sqlite"),
        )
        return table, table_ddl, trigger, trigger_ddl

    def _mysql_handles_timestamps(self) -> bool:
        """Whether maintenance reads a TIMESTAMP column: one the view names (or takes by ``*`` or NATURAL JOIN), or
        a primary key column, which identifies rows."""
        root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        names = {node.name.lower() for node in root.find_all(sqlglot_exp.Identifier)}
        every = any(
            isinstance(star.parent, (sqlglot_exp.Select, sqlglot_exp.Column)) for star in root.find_all(sqlglot_exp.Star)
        ) or any(str(join.args.get("method") or "").upper() == "NATURAL" for join in root.find_all(sqlglot_exp.Join))
        referenced = {table.lower() for table in self.view.referenced_tables}
        return any(
            is_timestamp(column)
            and (every or column.name.lower() in names or column.name in table.pk_columns)
            for name, table in self._schemas_lower.items() if name in referenced
            for column in table.columns.values()
        )

    def _emit_dialect_triggers_for_table(
        self,
        view_name: str,
        base_t: str,
        ins_stmts: List[str],
        del_stmts: List[str],
        upd_old_stmts: List[str],
        upd_new_stmts: List[str],
        upd_cleanup_old_stmts: Optional[List[str]] = None,
        trunc_stmts: Optional[List[str]] = None,
        where_new: Optional[str] = None,
        where_old: Optional[str] = None,
        update_key_columns: Optional[Sequence[str]] = None,
        sqlite_scan_order_columns: Optional[Sequence[str]] = None,
        sqlite_scan_order_guard: Optional[str] = None,
        pg_ai_body: Optional[str] = None,
        pg_ad_body: Optional[str] = None,
        pg_au_body: Optional[str] = None,
        pg_bracket: Optional[Any] = None,
        mysql_prelock: Optional[Dict[str, str]] = None,
        mysql_statement_guard: Optional[str] = None,
        mysql_same_group_cond: Optional[str] = None,
        mysql_same_group_stmts: Optional[List[str]] = None,
        sqlite_same_group_cond: Optional[str] = None,
        sqlite_same_group_stmts: Optional[List[str]] = None,
        sqlite_rebuild_stmts: Optional[List[str]] = None,
    ) -> Tuple[List[str], List[str], List[str]]:
        """Emit the INSERT/DELETE/UPDATE maintenance triggers of ``base_t``.

        ``sqlite_rebuild_stmts`` (SQLite) resets and repopulates every table of
        the plan from the base tables; it replaces the ``AFTER DELETE`` and
        ``AFTER UPDATE`` bodies of a cascade-parent source (see
        ``_sqlite_fk_cascade_rebuild_supported``) and is required for one.

        ``sqlite_scan_order_columns`` (SQLite) are columns the view does not read
        whose UPDATE only reorders a scan (the primary key, indexed columns). The
        trigger runs for such an UPDATE only when ``sqlite_scan_order_guard`` (a
        boolean over the new row) holds: the stored group may depend on the scan
        order. Otherwise the UPDATE changes nothing the view returns and writes
        no backing row."""
        self.compile_usage.trigger_tables.append(base_t)
        if self.dialect == Dialect.POSTGRES:
            # Statement-level transition-table triggers are the only
            # PostgreSQL mechanism (matview/dialects/pg_statement.py); every
            # strategy supplies set-based bodies, there is no row fallback.
            if pg_ai_body is None or pg_ad_body is None or pg_au_body is None:
                raise AssertionError(
                    f"no set-based PostgreSQL statement-level bodies for view {self.logical_view_name!r} on {base_t!r}"
                )
            trunc_body = "\n".join(trunc_stmts or [f"DELETE FROM {self._backing_table_name()};"])
            return self._pg_emit_statement_triggers(
                base_t,
                {"INSERT": pg_ai_body, "UPDATE": pg_au_body, "DELETE": pg_ad_body},
                trunc_body,
                bracket=pg_bracket,
            )

        log_vname = self.logical_view_name
        p = self.object_prefix if self.object_prefix else "__matview_"
        stem = f"{log_vname}__{base_t}"
        t_ai_name = self._bounded_ident(f"{p}trg_", stem, "_ai")
        t_ad_name = self._bounded_ident(f"{p}trg_", stem, "_ad")
        t_au_name = self._bounded_ident(f"{p}trg_", stem, "_au")
        t_bi_name = self._bounded_ident(f"{p}trg_", stem, "_bi")
        t_bu_name = self._bounded_ident(f"{p}trg_", stem, "_bu")
        q_base_t = self._q_source(base_t)
        ref_cols = self._referenced_columns_for_table(base_t)
        t_schema = self._schemas_lower.get(base_t.lower())
        schema_cols_by_lower = (
            {c.lower(): c_def for c, c_def in t_schema.columns.items()}
            if t_schema
            else {}
        )
        # Projection backing rows (and watermark-gated backfill triggers) depend
        # on key columns even when the public SELECT omits them. A key-only UPDATE
        # must therefore fire the maintenance trigger and must not be suppressed
        # by the dialect's unchanged-column guard (SQLite and MySQL/MariaDB).
        implicit_rowid_aliases: List[str] = []
        seen_ref_cols = {c.lower() for c in ref_cols}
        # A view that names the implicit rowid reads it, so an UPDATE of the rowid alone must maintain it too.
        named_rowids = () if t_schema and t_schema.without_rowid else self._named_implicit_rowids()
        order_cols: List[str] = []
        order_rowid_aliases: List[str] = []

        def _add_key_column(key_col: str, cols: List[str], rowid_aliases: List[str]) -> None:
            k_low = key_col.lower()
            if k_low in seen_ref_cols:
                return
            if (
                self.dialect == Dialect.SQLITE
                and k_low in ("rowid", "_rowid_", "oid")
                and k_low not in schema_cols_by_lower
            ):
                # An implicit rowid key (no declared column) is matched by an
                # `OF` list only under the name the UPDATE writes (`rowid`,
                # `_rowid_` or `oid`), so the list is omitted (every UPDATE
                # fires) and the row is guarded via `OLD.<alias> = NEW.<alias>`
                # in the WHEN clause.
                if k_low not in rowid_aliases:
                    rowid_aliases.append(k_low)
            else:
                cols.append(key_col)
                seen_ref_cols.add(k_low)

        for key_col in [*(update_key_columns or ()), *named_rowids]:
            _add_key_column(key_col, ref_cols, implicit_rowid_aliases)
        for key_col in sqlite_scan_order_columns or ():
            _add_key_column(key_col, order_cols, order_rowid_aliases)
        # SQLite fires "AFTER UPDATE OF cols" only when a listed column is in
        # the SET list; a referenced generated column changes when the columns
        # it is computed from do, so it disables the column filter (the WHEN
        # guard below still skips rows whose referenced values are unchanged).
        refs_generated = t_schema is not None and any(
            (cd := schema_cols_by_lower.get(c.lower())) is not None and cd.generated for c in ref_cols
        )
        # `UPDATE t SET rowid = ...` (or `_rowid_`/`oid`) matches an `OF` list by
        # the name written in the SET list, never by the INTEGER PRIMARY KEY
        # alias column it also changes, so those names are listed explicitly.
        rowid_names = (
            []
            if t_schema is None or t_schema.without_rowid
            else [a for a in ("rowid", "_rowid_", "oid") if a not in schema_cols_by_lower]
        )
        restricted_cols = [*ref_cols, *order_cols]
        upd_of_cols = list(restricted_cols)
        if any((cd := schema_cols_by_lower.get(c.lower())) is not None and cd.is_rowid_alias for c in restricted_cols):
            upd_of_cols += rowid_names
        upd_of_clause = (
            f" OF {', '.join(self._q(c) for c in upd_of_cols)}"
            if ref_cols
            and self.dialect == Dialect.SQLITE
            and not refs_generated
            and not implicit_rowid_aliases
            and not order_rowid_aliases
            else ""
        )
        # The writer-probe guard rejects an unconfigured connection before a
        # REPLACE conflict can delete a row without firing its DELETE trigger.
        # Only an UPDATE that sets a column read by the view, a column that can
        # conflict with another row, or the rowid can matter: it fires on
        # those alone, and on every UPDATE when that set is not decidable.
        unique_key_cols = self._sqlite_unique_key_columns(t_schema) if t_schema is not None else None
        guard_of_clause = (
            f" OF {', '.join(self._q(c) for c in dict.fromkeys([*restricted_cols, *unique_key_cols, *rowid_names]))}"
            if upd_of_clause and unique_key_cols is not None
            else ""
        )

        def _unchanged_conds(cols: Sequence[str], rowid_aliases: Sequence[str]) -> List[str]:
            conds: List[str] = []
            if not t_schema:
                return conds
            for c_name in cols:
                c_def = schema_cols_by_lower.get(c_name.lower())
                is_null = not (c_def.not_null if c_def else False)
                c_dt = c_def.data_type if c_def else None
                qc = self._q(c_name)
                conds.append(self._identical_row_values_sql(f"OLD.{qc}", f"NEW.{qc}", is_null, col_type=c_dt))
            conds.extend(f"OLD.{rowid_alias} = NEW.{rowid_alias}" for rowid_alias in rowid_aliases)
            return conds

        unchanged_conds = _unchanged_conds(ref_cols, implicit_rowid_aliases) if ref_cols else []
        changed_guard = f"NOT ({' AND '.join(unchanged_conds)})" if unchanged_conds else None
        order_unchanged_conds = _unchanged_conds(order_cols, order_rowid_aliases)
        if changed_guard and order_unchanged_conds:
            order_changed = f"NOT ({' AND '.join(order_unchanged_conds)})"
            if sqlite_scan_order_guard:
                order_changed = f"({order_changed} AND {sqlite_scan_order_guard})"
            changed_guard = f"{changed_guard} OR {order_changed}"
        if (
            self.dialect == Dialect.POSTGRES
            and getattr(self, "_alg_mode", None) == "single"
            and self._pgmy_native_recompute_items()
        ):
            # PostgreSQL order-sensitive aggregates follow the group's
            # sequential-scan (ctid) order. Every UPDATE writes a new row
            # version at a new ctid -- also one that changes no referenced
            # column -- and can thereby change the original view's float
            # result. Maintain (recompute) on every UPDATE.
            upd_of_clause = ""
            changed_guard = None

        cleanup_stmts = upd_cleanup_old_stmts or []

        if self.dialect == Dialect.SQLITE:
            def _to_sqlite_values_upsert(stmt: str) -> str:
                # Replace unconditional `SELECT <vals>\n    WHERE TRUE\n    ON CONFLICT`
                # with direct `VALUES (<vals>)\n    ON CONFLICT` to avoid an extra
                # SELECT subquery coroutine per row.
                try:
                    toks = _tokenize_sql(stmt, read="sqlite")
                except Exception:
                    return stmt
                depth = 0
                sel_idx: Optional[int] = None
                where_idx: Optional[int] = None
                for idx, tok in enumerate(toks):
                    if tok.token_type == SQLGlotTokenType.L_PAREN:
                        depth += 1
                    elif tok.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                        depth -= 1
                    elif depth == 0:
                        if sel_idx is None and tok.token_type == SQLGlotTokenType.SELECT:
                            sel_idx = idx
                        elif sel_idx is not None and where_idx is None:
                            if tok.token_type == SQLGlotTokenType.FROM:
                                return stmt
                            if tok.token_type == SQLGlotTokenType.WHERE:
                                where_idx = idx
                                break
                if (
                    sel_idx is not None
                    and where_idx is not None
                    and where_idx + 3 < len(toks)
                    and toks[where_idx + 1].token_type == SQLGlotTokenType.TRUE
                    and toks[where_idx + 2].token_type == SQLGlotTokenType.ON
                    and toks[where_idx + 3].text.upper() == "CONFLICT"
                ):
                    t_sel = toks[sel_idx]
                    t_where = toks[where_idx]
                    t_on = toks[where_idx + 2]
                    vals = stmt[t_sel.end + 1 : t_where.start].strip()
                    on_prefix = stmt[toks[where_idx + 1].end + 1 : t_on.start]
                    return f"{stmt[:t_sel.start]}VALUES ({vals}){on_prefix}{stmt[t_on.start:]}"
                return stmt

            # Every application writer must enable recursive_triggers. With it
            # OFF, SQLite's REPLACE conflict algorithm (INSERT OR REPLACE,
            # REPLACE, UPDATE OR REPLACE, or a plain INSERT/UPDATE hitting a
            # constraint declared ON CONFLICT REPLACE) deletes conflicting rows
            # without firing their DELETE triggers. A trigger cannot observe
            # the statement's conflict algorithm, so INSERT and UPDATE from an
            # unconfigured connection are rejected. DELETE is not guarded: it
            # never invokes REPLACE, and recursive_triggers=OFF only suppresses
            # a trigger already running higher on the same trigger stack
            # (matview triggers write only matview tables), so a DELETE from an
            # unconfigured connection is maintained exactly; any nested
            # INSERT/UPDATE it causes on a source table hits that table's guard.
            #
            # The guards detect the setting with a recursion probe instead of
            # reading ``pragma_recursive_triggers`` (see
            # ``_sqlite_writer_probe_statements``): SQLite refuses that
            # table-valued function inside a trigger on a connection whose
            # ``trusted_schema`` is OFF (the ``sqlite3`` shell default), which
            # would fail every write of even a correctly configured writer.
            probe_t = self._q(self._sqlite_writer_probe_table())
            guard_triggers = [
                render_procedural_sql(
                    "trigger_sqlite_before_guard",
                    trg_name=guard_name,
                    event=event,
                    of_clause=of_clause,
                    q_base_t=q_base_t,
                    q_probe_t=probe_t,
                )
                for guard_name, event, of_clause in (
                    (t_bi_name, "INSERT", ""),
                    (t_bu_name, "UPDATE", guard_of_clause),
                )
            ]
            guard_names = [t_bi_name, t_bu_name]
            lean_ins_stmts = [_to_sqlite_values_upsert(s) for s in ins_stmts]
            trig_ins = render_procedural_sql(
                "trigger_sqlite_after_insert",
                trg_name=t_ai_name,
                q_base_t=q_base_t,
                when_clause=where_new,
                body="\n    ".join(lean_ins_stmts),
            )
            # A cascade parent: its FK actions (and the cascaded rows' own
            # triggers) ran before its AFTER triggers, so each event that can
            # cascade into another source (DELETE and/or UPDATE) rebuilds from
            # the current state instead of applying a join delta. INSERT never
            # cascades and keeps the algebraic body, as does an event none of
            # whose FK actions reach another source.
            rebuild_events = self._sqlite_fk_cascade_rebuild_events().get(base_t.lower(), ())
            rebuild_body: Optional[str] = None
            if rebuild_events:
                if not sqlite_rebuild_stmts:
                    raise AssertionError(
                        f"no SQLite rebuild statements for cascade parent {base_t!r} of view {self.logical_view_name!r}"
                    )
                self._assert_sqlite_trigger_body_statements(sqlite_rebuild_stmts)
                rebuild_body = "\n    ".join(sqlite_rebuild_stmts)
            if rebuild_body is not None and "DELETE" in rebuild_events:
                trig_del = render_procedural_sql(
                    "trigger_sqlite_after_delete",
                    trg_name=t_ad_name,
                    q_base_t=q_base_t,
                    when_clause=where_old,
                    body=rebuild_body,
                )
            else:
                trig_del = render_procedural_sql(
                    "trigger_sqlite_after_delete",
                    trg_name=t_ad_name,
                    q_base_t=q_base_t,
                    when_clause=where_old,
                    body="\n    ".join(del_stmts),
                )
            if rebuild_body is not None and "UPDATE" in rebuild_events:
                # Unchanged referenced columns leave the view unchanged: a
                # cascade they do not cause changes no column the view reads
                # from this table, so the cascaded rows' own deltas are exact.
                trig_upd = render_procedural_sql(
                    "trigger_sqlite_after_update",
                    trg_name=t_au_name,
                    upd_of_clause=upd_of_clause,
                    q_base_t=q_base_t,
                    when_clause=changed_guard,
                    body=rebuild_body,
                )
                return [trig_ins, trig_del, trig_upd], [t_ai_name, t_ad_name, t_au_name], []
            upd_new_guarded = (
                [self._apply_where_guard_to_stmt(s, where_new) for s in upd_new_stmts]
                if where_new
                else [_to_sqlite_values_upsert(s) for s in upd_new_stmts]
            )
            upd_stmts = (
                [self._apply_where_guard_to_stmt(s, where_old) for s in upd_old_stmts]
                + upd_new_guarded
                + [self._apply_where_guard_to_stmt(s, where_old) for s in cleanup_stmts]
            )
            if sqlite_same_group_cond and sqlite_same_group_stmts == []:
                # A row that keeps its group changes nothing stored: skip it.
                move_when = (
                    f"({changed_guard}) AND NOT ({sqlite_same_group_cond})"
                    if changed_guard
                    else f"NOT ({sqlite_same_group_cond})"
                )
                trig_upd = render_procedural_sql(
                    "trigger_sqlite_after_update",
                    trg_name=t_au_name,
                    upd_of_clause=upd_of_clause,
                    q_base_t=q_base_t,
                    when_clause=move_when,
                    body="\n    ".join(upd_stmts),
                )
                t_names = guard_names + [t_ai_name, t_ad_name, t_au_name]
                return guard_triggers + [trig_ins, trig_del, trig_upd], t_names, []
            if sqlite_same_group_cond and sqlite_same_group_stmts:
                move_when = (
                    f"({changed_guard}) AND NOT ({sqlite_same_group_cond})"
                    if changed_guard
                    else f"NOT ({sqlite_same_group_cond})"
                )
                same_when_parts: List[str] = []
                if changed_guard:
                    same_when_parts.append(f"({changed_guard})")
                same_when_parts.append(f"({sqlite_same_group_cond})")
                if where_new:
                    same_when_parts.append(f"({where_new})")
                same_when = " AND ".join(same_when_parts)
                trig_upd = render_procedural_sql(
                    "trigger_sqlite_after_update",
                    trg_name=t_au_name,
                    upd_of_clause=upd_of_clause,
                    q_base_t=q_base_t,
                    when_clause=move_when,
                    body="\n    ".join(upd_stmts),
                )
                t_aus_name = self._bounded_ident(f"{p}trg_", stem, "_aus")
                trig_upd_same = render_procedural_sql(
                    "trigger_sqlite_after_update",
                    trg_name=t_aus_name,
                    upd_of_clause=upd_of_clause,
                    q_base_t=q_base_t,
                    when_clause=same_when,
                    body="\n    ".join(sqlite_same_group_stmts),
                )
                t_names = guard_names + [t_ai_name, t_ad_name, t_au_name, t_aus_name]
                return guard_triggers + [trig_ins, trig_del, trig_upd, trig_upd_same], t_names, []
            trig_upd = render_procedural_sql(
                "trigger_sqlite_after_update",
                trg_name=t_au_name,
                upd_of_clause=upd_of_clause,
                q_base_t=q_base_t,
                when_clause=changed_guard,
                body="\n    ".join(upd_stmts),
            )
            t_names = guard_names + [t_ai_name, t_ad_name, t_au_name]
            return guard_triggers + [trig_ins, trig_del, trig_upd], t_names, []

        elif self.dialect == Dialect.MYSQL:
            # A TIMESTAMP copied through a zone with a DST fold would change instant: maintain in UTC.
            zone_pins = [SessionPin("time_zone", "'+00:00'", "VARCHAR(64)")] if self._mysql_utc_maintenance() else []
            session_pins = self._mysql_trigger_session_pins()
            row_pins = zone_pins + session_pins
            cut_message = self._mysql_group_concat_cut_message()
            ins_block = "\n        ".join(ins_stmts)
            del_block = "\n        ".join(del_stmts)
            minus_block = "\n        ".join(upd_old_stmts)
            plus_block = "\n        ".join(upd_new_stmts)
            cleanup_block = "\n        ".join(cleanup_stmts)

            def _guarded_body(body: str) -> str:
                if not mysql_statement_guard:
                    return body
                return f"{mysql_statement_guard}\n{body}"

            ins_section = (
                f"IF ({where_new}) THEN\n        {ins_block}\n    END IF;"
                if where_new and ins_block
                else ins_block
            )
            del_section = (
                f"IF ({where_old}) THEN\n        {del_block}\n    END IF;"
                if where_old and del_block
                else del_block
            )
            old_section = (
                f"IF ({where_old}) THEN\n        {minus_block}\n    END IF;"
                if where_old and minus_block
                else minus_block
            )
            new_section = (
                f"IF ({where_new}) THEN\n        {plus_block}\n    END IF;"
                if where_new and plus_block
                else plus_block
            )
            clean_section = (
                f"\n    IF ({where_old}) THEN\n        {cleanup_block}\n    END IF;"
                if where_old and cleanup_block
                else (f"\n    {cleanup_block}" if cleanup_block else "")
            )

            # MariaDB fires AFTER UPDATE for a row whose UPDATE IGNORE was
            # skipped on a duplicate key or foreign-key violation (the row keeps
            # its OLD values; MySQL does not fire). Apply the change only when
            # the row is no longer in its OLD state: compared with OLD, which is
            # read from storage, so the comparison is exact for every type.
            # (Without the changed-column guard, the update maintenance
            # recomputes from the table and is idempotent; no guard is added.)
            # - All row-identity comparisons live inside `SUM(IF(<cmp>, 1, 0))`
            #   in the SELECT list rather than in WHERE: MariaDB's WHERE-clause
            #   optimizer has two bugs with trigger `OLD` references — (1) combining
            #   a key equality with `c.ts <=> OLD.ts` on TIMESTAMP(n) evaluates to
            #   FALSE via cond_equal truncation, and (2) `c.u <=> OLD.u` on a
            #   nullable UNIQUE index when `OLD.u IS NULL` is mis-optimized as a
            #   single-row const lookup. Keeping only non-NULL key `=` (or single-
            #   column `IS NULL`) in WHERE preserves index access while avoiding
            #   both optimizer bugs.
            # - With a PK or all-NOT NULL UNIQUE key, every row is uniquely
            #   identified, so an O(1) keyed count=0 check in AFTER UPDATE suffices.
            # - With only nullable UNIQUE key(s) or a keyless FK table, rows
            #   whose every unique key contains NULL (or keyless rows) can have
            #   identical twins. For those rows, a BEFORE UPDATE trigger records
            #   the pre-update count of rows identical to OLD into a per-(view,
            #   table) session variable, and AFTER UPDATE applies only when that
            #   count strictly decreased (under LOCK IN SHARE MODE, preventing
            #   stale snapshot views and blocking concurrent twin inserts under
            #   REPEATABLE READ).
            def _cmp_old_expr(cmp_cols: Sequence[str]) -> str:
                parts: List[str] = []
                for c in cmp_cols:
                    cd = schema_cols_by_lower.get(c.lower())
                    parts.append(
                        self._identical_row_values_sql(
                            f"__mv_cur.{self._q(c)}",
                            f"OLD.{self._q(c)}",
                            True,
                            col_type=(cd.data_type if cd is not None else None),
                        )
                    )
                return " AND ".join(parts)

            def _keyed_count_zero_expr(key_cols: Sequence[str], cmp_cols: Sequence[str]) -> str:
                key_where = " AND ".join(f"__mv_cur.{self._q(c)} = OLD.{self._q(c)}" for c in key_cols)
                return (
                    f"(SELECT COALESCE(SUM(IF({_cmp_old_expr(cmp_cols)}, 1, 0)), 0) "
                    f"FROM {q_base_t} AS __mv_cur WHERE {key_where} LOCK IN SHARE MODE) = 0"
                )

            def _dedup_cols_ci(cols: Sequence[str]) -> List[str]:
                out_cols: List[str] = []
                seen_low: Set[str] = set()
                for c in cols:
                    cl = c.lower()
                    if cl not in seen_low:
                        seen_low.add(cl)
                        out_cols.append(c)
                return out_cols

            applied: Optional[str] = None
            bu_count_stmt: Optional[str] = None
            if self.engine_version.is_mariadb and t_schema is not None and ref_cols and changed_guard:
                nonnull_key, nullable_uniques, has_nonkey_skip = self._mariadb_row_keys(t_schema)
                if nonnull_key is not None:
                    cmp_cols = _dedup_cols_ci([*nonnull_key, *ref_cols])
                    # A locking read: a consistent (snapshot) read here would open
                    # the statement's read view before the maintenance statements
                    # lock the backing rows, and MariaDB's snapshot isolation
                    # (innodb_snapshot_isolation) then fails them with 1020 when a
                    # concurrent writer committed in between (CI, MariaDB 11.8/12.3:
                    # test_avg_concurrent_maintenance). The row is the one this
                    # statement just wrote and already holds locked; a trigger may
                    # not take FOR UPDATE on its own table (1442), LOCK IN SHARE
                    # MODE reads the latest version without a read view.
                    applied = _keyed_count_zero_expr(nonnull_key, cmp_cols)
                elif nullable_uniques or has_nonkey_skip:
                    all_uq_cols = _dedup_cols_ci([c for cols in nullable_uniques for c in cols])
                    cmp_cols = _dedup_cols_ci([*all_uq_cols, *ref_cols])
                    var_hash = hashlib.sha256(f"{p}|{log_vname}|{base_t}".encode("utf-8")).hexdigest()[:12]
                    bu_count_var = f"@__mv_oc_{var_hash}"
                    cmp_old_unkeyed = _cmp_old_expr(cmp_cols)
                    # Only emit single-column `IS NULL` index filters in WHERE
                    # (never `c.u <=> OLD.u` on a UNIQUE index when OLD.u is NULL).
                    single_null_filters = [
                        f"__mv_cur.{self._q(uq[0])} IS NULL"
                        for uq in nullable_uniques
                        if len(uq) == 1
                    ]
                    unkeyed_where = f" WHERE {' AND '.join(single_null_filters)}" if single_null_filters else ""
                    unkeyed_count_sql = (
                        f"SELECT COALESCE(SUM(IF({cmp_old_unkeyed}, 1, 0)), 0) "
                        f"FROM {q_base_t} AS __mv_cur{unkeyed_where} LOCK IN SHARE MODE"
                    )
                    bu_select = (
                        f"SELECT COALESCE(SUM(IF({cmp_old_unkeyed}, 1, 0)), 0) INTO {bu_count_var} "
                        f"FROM {q_base_t} AS __mv_cur{unkeyed_where} LOCK IN SHARE MODE;"
                    )
                    after_count_lt = f"({unkeyed_count_sql}) < {bu_count_var}"
                    if nullable_uniques:
                        old_unkeyed = " AND ".join(
                            "(" + " OR ".join(f"OLD.{self._q(c)} IS NULL" for c in uq) + ")"
                            for uq in nullable_uniques
                        )
                        bu_count_stmt = f"IF ({old_unkeyed}) THEN\n        {bu_select}\n    END IF;"
                        when_clauses: List[str] = []
                        for uq in nullable_uniques:
                            k_not_null = " AND ".join(f"OLD.{self._q(c)} IS NOT NULL" for c in uq)
                            uq_cmp = _dedup_cols_ci([*uq, *ref_cols])
                            when_clauses.append(
                                f"WHEN {k_not_null} THEN {_keyed_count_zero_expr(uq, uq_cmp)}"
                            )
                        if not has_nonkey_skip:
                            new_all_have_null = " AND ".join(
                                "(" + " OR ".join(f"NEW.{self._q(c)} IS NULL" for c in uq) + ")"
                                for uq in nullable_uniques
                            )
                            else_expr = f"(({new_all_have_null}) OR {after_count_lt})"
                        else:
                            else_expr = after_count_lt
                        applied = "(CASE " + " ".join(when_clauses) + f" ELSE {else_expr} END)"
                    else:
                        bu_count_stmt = bu_select
                        applied = after_count_lt
            upd_guard_open = f"IF ({changed_guard}) THEN\n    " if changed_guard else ""
            upd_guard_close = "\n    END IF;" if changed_guard else ""
            # The ignored-row check nests inside the changed-row guard (it runs
            # only for rows whose referenced values changed).
            after_guard_open = upd_guard_open + (f"IF {applied} THEN\n    " if applied else "")
            after_guard_close = ("\n    END IF;" if applied else "") + upd_guard_close
            upd_inner = (
                f"{old_section}\n    {new_section}{clean_section}"
                if old_section.strip()
                else f"{new_section}{clean_section}"
            )
            if mysql_same_group_cond and mysql_same_group_stmts:
                same_cond_parts: List[str] = []
                if where_old:
                    same_cond_parts.append(f"({where_old})")
                if where_new:
                    same_cond_parts.append(f"({where_new})")
                same_cond_parts.append(f"({mysql_same_group_cond})")
                full_same_cond = " AND ".join(same_cond_parts)
                same_block = "\n        ".join(mysql_same_group_stmts)
                upd_inner = (
                    f"IF ({full_same_cond}) THEN\n"
                    f"        {same_block}\n"
                    f"    ELSE\n"
                    f"        {upd_inner}\n"
                    f"    END IF;"
                )

            trig_ins = render_procedural_sql(
                "mysql_row_trigger", pins=row_pins, group_concat_cut_message=cut_message,
                trg_name=t_ai_name,
                event="INSERT",
                q_base_t=q_base_t,
                body=_guarded_body(ins_section),
            )
            trig_del = render_procedural_sql(
                "mysql_row_trigger", pins=row_pins, group_concat_cut_message=cut_message,
                trg_name=t_ad_name,
                event="DELETE",
                q_base_t=q_base_t,
                body=_guarded_body(del_section),
            )
            trig_upd = render_procedural_sql(
                "mysql_row_trigger", pins=row_pins, group_concat_cut_message=cut_message,
                trg_name=t_au_name,
                event="UPDATE",
                q_base_t=q_base_t,
                body=_guarded_body(f"{after_guard_open}{upd_inner}{after_guard_close}"),
            )
            t_names = [t_ai_name, t_ad_name, t_au_name]
            if not mysql_prelock and not bu_count_stmt:
                return [trig_ins, trig_del, trig_upd], t_names, []

            t_bu_name = self._bounded_ident(f"{p}trg_", stem, "_bu")
            if not mysql_prelock:
                assert bu_count_stmt is not None
                trig_bu = render_procedural_sql(
                    "mysql_row_trigger", pins=zone_pins, trg_name=t_bu_name, timing="BEFORE", event="UPDATE",
                    q_base_t=q_base_t, body=bu_count_stmt,
                )
                return [trig_bu, trig_ins, trig_del, trig_upd], [t_bu_name, *t_names], []

            # Lock the affected existing group rows before the base row is
            # written (see _mysql_group_prelock).
            def _guarded(cond: Optional[str], stmt: str) -> str:
                return f"IF ({cond}) THEN\n        {stmt}\n    END IF;" if cond else stmt

            lock_new = mysql_prelock["lock_new"]
            lock_old = mysql_prelock["lock_old"]
            g_new = _guarded(where_new, lock_new)
            g_old = _guarded(where_old, lock_old)
            bu_body = (
                f"IF ({mysql_prelock['new_first']}) THEN\n    {g_new}\n    {g_old}\n"
                f"    ELSE\n    {g_old}\n    {g_new}\n    END IF;"
            )
            # Keep prelock (mv_table) before bu_count_stmt (base_t) to preserve
            # the mv_table -> base_t lock ordering, and keep bu_count_stmt
            # outside changed_guard so user BEFORE UPDATE triggers mutating NEW
            # still see the pre-update OLD count.
            bu_full_body = f"{upd_guard_open}{bu_body}{upd_guard_close}"
            if bu_count_stmt:
                bu_full_body = f"{bu_full_body}\n    {bu_count_stmt}"
            t_bi_name = self._bounded_ident(f"{p}trg_", stem, "_bi")
            t_bd_name = self._bounded_ident(f"{p}trg_", stem, "_bd")
            trig_bi = render_procedural_sql(
                "mysql_row_trigger", pins=zone_pins, trg_name=t_bi_name, timing="BEFORE", event="INSERT",
                q_base_t=q_base_t, body=g_new,
            )
            trig_bd = render_procedural_sql(
                "mysql_row_trigger", pins=zone_pins, trg_name=t_bd_name, timing="BEFORE", event="DELETE",
                q_base_t=q_base_t, body=g_old,
            )
            trig_bu = render_procedural_sql(
                "mysql_row_trigger", pins=zone_pins, trg_name=t_bu_name, timing="BEFORE", event="UPDATE",
                q_base_t=q_base_t, body=bu_full_body,
            )
            return (
                [trig_bi, trig_bd, trig_bu, trig_ins, trig_del, trig_upd],
                [t_bi_name, t_bd_name, t_bu_name, *t_names],
                [],
            )

        return [], [], []

