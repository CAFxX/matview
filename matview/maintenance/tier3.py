"""Tier 3: Universal atomic query refresh rules."""

from __future__ import annotations

from typing import Any, List, Optional, Set, Tuple

from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from ..bound_sql import Slot, bound_sql
from .._host import MixinHost
from ..dialects.pg_statement import PgStatementBracket
from ..engines import (
    Dialect,
    UnsupportedMaterializedViewError,
    _sqlglot_dialect,
)
from ..name_binding import guard_mariadb_scratch_table, pg_dollar_quote
from ..native_functions import query_has_unmodelled_call
from ..logical_ir import (
    IncrementalBackfillSpec,
    MaterializedViewPlan,
    SelectItem,
    ViewSpec,
)
from ..sql_frontend import (
    _extract_set_op_branches_from_ast,
    _set_operation_arm_tree,
    _parse_single_create_view_stmt,
    _tokenize_sql,
    _unwrap_outer_parens,
    parse_sql_ast,
)


class Tier3Mixin(MixinHost):
    @staticmethod
    def _pg_execute_fresh_plan_stmt(sql: str) -> str:
        """PL/pgSQL ``EXECUTE`` of ``sql`` (planned at every execution, never
        cached), dollar-quoted with a tag that does not occur in ``sql``."""
        return f"EXECUTE {pg_dollar_quote(sql, '__mv_q')};"

    def _compile_tier3_atomic_sync(self) -> MaterializedViewPlan:
        view_name = self.view.view_name
        mv_table = self._backing_table_name()
        col_defs_sql: List[str] = []
        user_columns: List[str] = []

        extra_auto_cols = self._auto_backing_extra_index_cols()
        indexed_cols_lower = self._indexed_column_names_lower(extra_auto_cols)

        def _parse_and_expand_setop_branches() -> Optional[Tuple[List[ViewSpec], Any]]:
            if self.dialect == Dialect.SQLITE or not self.view.has_compound_set_op:
                return None
            raw_q = self.view.raw_select_sql.strip()
            q_ast = parse_sql_ast(raw_q, dialect=self.dialect)
            if not isinstance(q_ast, sqlglot_exp.SetOperation):
                return None
            _, b_sqls = _extract_set_op_branches_from_ast(q_ast, raw_q, dialect=self.dialect)
            if len(b_sqls) < 2:
                return None
            # PostgreSQL resolves the column types over the parse tree (`a UNION (b UNION c)` is
            # not `(a UNION b) UNION c`): take the pairwise structure from the AST and, when
            # parenthesised arms are themselves set operations, every leaf arm as well (the
            # token splitter only sees the depth-0 arms and would type a nested arm by its
            # first SELECT alone).
            leaf_nodes, arm_tree = _set_operation_arm_tree(q_ast)
            if len(leaf_nodes) != len(b_sqls):
                b_sqls = [leaf.sql(_sqlglot_dialect(self.dialect)) for leaf in leaf_nodes]
            with_node = q_ast.args.get("with_") or q_ast.args.get("with")
            with_prefix = (
                with_node.sql(_sqlglot_dialect(self.dialect)) + " "
                if isinstance(with_node, sqlglot_exp.With)
                else ""
            )
            known_t = set(self._schemas_lower.keys())
            expanded_bs: List[ViewSpec] = []
            for bi, b_sql in enumerate(b_sqls):
                b_raw = b_sql.strip()
                sg_d = _sqlglot_dialect(self.dialect)
                if bi > 0:
                    # The token splitter leaves a set-operator quantifier (``EXCEPT ALL``,
                    # ``INTERSECT DISTINCT``, ``UNION DISTINCT``) at the head of the next arm.
                    # Only the arm's column types matter here (ops are not consulted), so drop it.
                    b_toks = _tokenize_sql(b_raw, read=sg_d)
                    if (
                        len(b_toks) >= 2
                        and b_toks[0].token_type in (SQLGlotTokenType.ALL, SQLGlotTokenType.DISTINCT)
                        and b_toks[1].token_type in (
                            SQLGlotTokenType.L_PAREN,
                            SQLGlotTokenType.SELECT,
                            SQLGlotTokenType.WITH,
                            SQLGlotTokenType.VALUES,
                            SQLGlotTokenType.TABLE,
                        )
                    ):
                        b_raw = b_raw[b_toks[1].start:]
                b_clean = _unwrap_outer_parens(b_raw, dialect=self.dialect)
                if with_prefix:
                    clean_toks = _tokenize_sql(b_clean, read=sg_d)
                    if not clean_toks or clean_toks[0].token_type != SQLGlotTokenType.WITH:
                        b_clean = f"{with_prefix}{b_clean}"
                bs = _parse_single_create_view_stmt(
                    f"CREATE VIEW __t3_set_b_{bi} AS {b_clean}",
                    known_tables=known_t,
                    dialect=self.dialect,
                )
                if len(bs.select_items) == 1 and bs.select_items[0].raw_expr.strip() == "*":
                    exp_items: List[SelectItem] = []
                    seen_names_low: Set[str] = set()
                    has_join = len(bs.joins or ()) > 1
                    for j_idx, bj in enumerate(bs.joins or ()):
                        bt_sc = self._schemas_lower.get(bj.table_name.lower())
                        if bt_sc is None:
                            exp_items = []
                            break
                        for c_def in bt_sc.columns.values():
                            if c_def.name.lower() in seen_names_low:
                                # Duplicate column names from multi-table SELECT * cannot be
                                # disambiguated safely into a positional merged schema.
                                return None
                            seen_names_low.add(c_def.name.lower())
                            qual_raw = (
                                f"{self._q(bj.alias)}.{self._q(c_def.name)}"
                                if has_join
                                else self._q(c_def.name)
                            )
                            exp_items.append(
                                SelectItem(
                                    raw_expr=qual_raw,
                                    alias=c_def.name,
                                    is_aggregate=False,
                                    source_col=c_def.name if j_idx == 0 else None,
                                )
                            )
                    if not exp_items:
                        return None
                    bs = ViewSpec(
                        view_name=bs.view_name,
                        raw_select_sql=bs.raw_select_sql,
                        base_table=bs.base_table,
                        joins=bs.joins,
                        referenced_tables=bs.referenced_tables,
                        select_items=tuple(exp_items),
                    )
                expanded_bs.append(bs)
            if (
                len(expanded_bs) == len(b_sqls)
                and expanded_bs[0].select_items
                and all(len(bs.select_items) == len(expanded_bs[0].select_items) for bs in expanded_bs)
                and all(not any(it.raw_expr.strip() == "*" for it in bs.select_items) for bs in expanded_bs)
            ):
                return expanded_bs, arm_tree
            return None

        col_types_by_pos: List[str] = []
        if len(self.view.select_items) == 1 and self.view.select_items[0].raw_expr.strip() == "*":
            setop_star_done = False
            try:
                expanded = _parse_and_expand_setop_branches()
            except UnsupportedMaterializedViewError:
                raise
            except Exception:
                expanded = None
            if expanded is not None:
                expanded_bs, expanded_tree = expanded
                m_ctx = self._union_all_common_ctx(expanded_bs, expanded_tree)
                if m_ctx.primary_schema:
                    for fb_it in expanded_bs[0].select_items:
                        user_columns.append(fb_it.alias)
                        bound_t = self._bound_output_type(fb_it.alias)
                        dt = bound_t or m_ctx.primary_schema.columns[fb_it.alias].data_type
                        if self.dialect == Dialect.MYSQL and not bound_t and dt.upper() == "TEXT" and fb_it.alias.lower() in indexed_cols_lower:
                            dt = "VARCHAR(255)"
                        col_types_by_pos.append(dt)
                        col_defs_sql.append(f"{self._q(fb_it.alias)} {dt}")
                    setop_star_done = True
            if not setop_star_done:
                for j in self.view.joins or []:
                    t_schema = self._schemas_lower.get(j.table_name.lower())
                    if t_schema:
                        for c_def in t_schema.columns.values():
                            if c_def.name not in user_columns:
                                user_columns.append(c_def.name)
                                bound_t = self._bound_output_type(c_def.name)
                                dt = "BLOB" if self.dialect == Dialect.SQLITE else bound_t or self._normalize_dialect_type(c_def.data_type)
                                if self.dialect == Dialect.MYSQL and not bound_t and dt.upper() == "TEXT" and c_def.name.lower() in indexed_cols_lower:
                                    dt = "VARCHAR(255)"
                                col_types_by_pos.append(dt)
                                col_defs_sql.append(f"{self._q(c_def.name)} {dt}")
                if not user_columns and self.primary_schema:
                    for c_def in self.primary_schema.columns.values():
                        user_columns.append(c_def.name)
                        bound_t = self._bound_output_type(c_def.name)
                        dt = "BLOB" if self.dialect == Dialect.SQLITE else bound_t or self._normalize_dialect_type(c_def.data_type)
                        if self.dialect == Dialect.MYSQL and not bound_t and dt.upper() == "TEXT" and c_def.name.lower() in indexed_cols_lower:
                            dt = "VARCHAR(255)"
                        col_types_by_pos.append(dt)
                        col_defs_sql.append(f"{self._q(c_def.name)} {dt}")
        else:
            # For top-level compound set operations (e.g. UNION ALL ... ORDER BY / LIMIT,
            # keyless UNION ALL, or multi-branch INTERSECT/EXCEPT), widen each column's
            # storage type across all branches rather than using only branch 0.
            # A view the server typed (a set-returning or unclassified call in an
            # arm) takes the types the server reports for the set operation's output.
            setop_col_types: Optional[List[str]] = self._server_result_column_types()
            parsed = None
            # The branch typing also refuses arm conversions that the
            # incremental casts cannot reproduce (a REAL pair holding an exact
            # arm), whatever types are stored. It cannot type a call sqlglot
            # does not model (only the engine can); such a view keeps the
            # engine's types alone, as before the binder stored them.
            if setop_col_types is None or not query_has_unmodelled_call(self.view, self.dialect):
                try:
                    parsed = _parse_and_expand_setop_branches()
                except UnsupportedMaterializedViewError:
                    raise
                except Exception:
                    parsed = None
            if parsed is not None and len(parsed[0][0].select_items) == len(self.view.select_items):
                parsed_bs, parsed_tree = parsed
                m_ctx = self._union_all_common_ctx(parsed_bs, parsed_tree)
                if setop_col_types is None and m_ctx.primary_schema:
                    setop_col_types = [
                        m_ctx.primary_schema.columns[fb_it.alias].data_type
                        for fb_it in parsed_bs[0].select_items
                    ]

            for col_i, item in enumerate(self.view.select_items):
                user_columns.append(item.alias)
                if self.dialect == Dialect.SQLITE:
                    # Tier 3 handles CTEs, compound set operations, ORDER BY,
                    # and compound aggregate expressions where any declared
                    # SQLite affinity could coerce runtime storage classes.
                    col_type = "BLOB"
                elif setop_col_types is not None and col_i < len(setop_col_types):
                    col_type = setop_col_types[col_i]
                else:
                    col_type = self._infer_expr_storage_type(item)
                if self.dialect == Dialect.MYSQL and not self._bound_output_type(item.alias) and col_type.upper() == "TEXT" and item.alias.lower() in indexed_cols_lower:
                    col_type = "VARCHAR(255)"
                col_types_by_pos.append(col_type)
                col_defs_sql.append(f"{self._q(item.alias)} {col_type}")

        index_ddls, index_names = self._build_all_index_ddls(
            mv_table=mv_table,
            auto_group_cols=(),
            has_pk_on_group_cols=False,
            extra_auto_index_cols=extra_auto_cols,
        )

        backing_table_ddl = self._create_table_ddl(
            mv_table,
            col_defs_sql,
            is_backing_store=True,
        )

        reader_view_ddl, ro_trigs, ro_trig_names, ro_fn_names = (
            self._build_readonly_view_and_triggers(view_name, mv_table, user_columns)
        )

        # MariaDB: a subquery predicate the server would answer from the refresh's earlier
        # execution is refreshed by the original query prepared afresh (below), which needs
        # no NULL guard either.
        fresh = self.dialect == Dialect.MYSQL and self._mariadb_fresh_refresh()
        raw_query = self._rewrite_sqlite_total_in_sql(
            self.view.raw_select_sql.strip().rstrip(";"), guard_in_subqueries=not fresh
        )
        raw_query = self._mysql_inject_big_result_if_needed(raw_query)
        q_user_columns = [self._q(c) for c in user_columns]
        cols_csv = ", ".join(q_user_columns)
        def _is_star_item(item_expr: str) -> bool:
            try:
                node = parse_sql_ast(item_expr, dialect=self.dialect)
            except Exception:
                return False
            return isinstance(node, sqlglot_exp.Star) or (
                isinstance(node, sqlglot_exp.Column) and isinstance(node.this, sqlglot_exp.Star)
            )

        has_unexpanded_star = any(_is_star_item(it.raw_expr) for it in self.view.select_items)
        pg_alias_list = (
            f" ({cols_csv})"
            if self.dialect == Dialect.POSTGRES and not has_unexpanded_star
            else ""
        )
        initial_populate_sql = f"INSERT INTO {mv_table} ({cols_csv})\n{raw_query};"

        ord_t3 = ", ".join(
            self._pg_offset_order_expr(c, col_types_by_pos[k - 1] if k - 1 < len(col_types_by_pos) else "", k)
            for k, c in enumerate(user_columns, start=1)
        )
        # PostgreSQL renames the columns in the alias list. The others take them by
        # position, as the initial population does: an unaliased expression has no
        # usable name.
        projection = cols_csv if self.dialect == Dialect.POSTGRES else "*"
        inc_spec = IncrementalBackfillSpec(
            mode="offset_batch",
            offset_insert_template=bound_sql(
                f"INSERT INTO {mv_table} ({cols_csv})\n"
                f"SELECT {projection} FROM (\n{raw_query}\n) AS __mv_init{pg_alias_list}\n"
                f"ORDER BY {ord_t3}\n"
                "LIMIT ", Slot.NEXT, " OFFSET ", Slot.NEXT, ";",
            ),
        )

        refresh_query = self._mysql_apply_locking_read(raw_query)
        refresh_stmts = [
            f"DELETE FROM {mv_table};",
            f"INSERT INTO {mv_table} ({cols_csv})\n    {refresh_query};",
        ]
        temporary_tables: List[str] = []
        if fresh:
            # MariaDB keeps a trigger statement parsed once, and with it state of the subquery
            # predicates from its earlier executions. Reading the query into a temporary table
            # created afresh at every firing changes the definition of a table the statement
            # uses, so the server prepares it again (MDEV-5816, 11.2+) and evaluates the
            # original query as a later read of the live view does. The DELETE stays first: its
            # row locks on the store order concurrent refreshes as before.
            q_fresh = self._bounded_ident(f"{self.object_prefix or '__matview_'}fresh_", self.logical_view_name)
            refresh_stmts = [
                f"DELETE FROM {mv_table};",
                *guard_mariadb_scratch_table(q_fresh, (
                    f"CREATE TEMPORARY TABLE {q_fresh} LIKE {mv_table};",
                    f"INSERT INTO {q_fresh} ({cols_csv})\n    {refresh_query};",
                    f"INSERT INTO {mv_table} ({cols_csv}) SELECT {cols_csv} FROM {q_fresh};",
                )),
            ]
            temporary_tables.append(q_fresh)

        trigger_ddls: List[str] = []
        trig_names: List[str] = []
        fn_names: List[str] = []
        is_pg = self.dialect == Dialect.POSTGRES
        if is_pg:
            # PostgreSQL: the original query runs through EXECUTE, so every
            # refresh plans it afresh under the current statistics and planner
            # settings, as a read of the live view does. A static statement
            # in the PL/pgSQL trigger would keep the plan cached by the
            # session's first refresh: after a planner-setting change
            # (enable_hashagg, work_mem, ...) the refresh fed an order-sensitive
            # aggregate (STRING_AGG / ARRAY_AGG without ORDER BY, a float
            # SUM/AVG) its rows in another order than the live view.
            refresh_stmts = [
                f"DELETE FROM {mv_table};",
                self._pg_execute_fresh_plan_stmt(f"INSERT INTO {mv_table} ({cols_csv})\n    {raw_query}"),
            ]
        # PostgreSQL: one per-view lock row serializes the full recompute;
        # the DELETE/INSERT run after it (fresh READ COMMITTED snapshot).
        pg_refresh = "\n".join([self._pg_view_lock_stmt(), *refresh_stmts]) if is_pg else None
        pg_lock_tbl = self._pg_view_lock_table() if is_pg else ""
        for ref_idx, ref_table in enumerate(self._trigger_sources()):
            pg_bracket = None
            if is_pg:
                src_bit = (1 << ref_idx) if ref_idx < 60 else ((1 << 60) | (1 << 61))
                pg_bracket = PgStatementBracket(
                    lock_table=pg_lock_tbl,
                    source_bit=src_bit,
                    overlap_refresh_sql=pg_refresh or "",
                )
            t_ddls, t_ns, f_ns = self._emit_dialect_triggers_for_table(
                view_name=view_name,
                base_t=ref_table,
                ins_stmts=refresh_stmts,
                del_stmts=refresh_stmts,
                upd_old_stmts=[],
                upd_new_stmts=refresh_stmts,
                trunc_stmts=[self._pg_view_lock_stmt(), *refresh_stmts] if is_pg else refresh_stmts,
                pg_ai_body=pg_refresh,
                pg_ad_body=pg_refresh,
                pg_au_body=pg_refresh,
                pg_bracket=pg_bracket,
                mysql_statement_guard=self._mysql_cross_source_join_guard(),
            )
            trigger_ddls.extend(t_ddls)
            trig_names.extend(t_ns)
            fn_names.extend(f_ns)

        return MaterializedViewPlan(
            dialect=self.dialect,
            strategy=self.strategy,
            view_spec=self.view,
            backing_table_name=mv_table,
            backing_table_ddl=backing_table_ddl,
            auxiliary_table_ddls=self._pg_view_lock_ddls() if is_pg else [],
            auxiliary_table_names=[self._pg_view_lock_table()] if is_pg else [],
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
            trigger_temporary_tables=temporary_tables,
        )

