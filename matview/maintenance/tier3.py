"""Tier 3: Universal atomic query refresh rules."""

from __future__ import annotations

import re
from typing import Any, List, Optional, Sequence, Set, Tuple

from sqlglot import exp as sqlglot_exp

from ..aggregate_semantics import call_name, iter_unordered_order_sensitive_calls
from ..bound_sql import Slot, bound_sql
from .._host import MixinHost
from ..dialects.pg_statement import PgStatementBracket
from ..engines import (
    Dialect,
    UnsupportedMaterializedViewError,
    _sqlglot_dialect,
)
from ..key_collation import mysql_collation_has_spelling_variants
from ..name_binding import guard_mariadb_scratch_table, pg_dollar_quote
from ..native_functions import query_has_unmodelled_call
from ..planner_exact_routing import _ALGEBRAIC_AGGREGATE_NAMES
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
    _unwrap_outer_parens,
    parse_sql_ast,
)


class Tier3Mixin(MixinHost):
    @staticmethod
    def _pg_execute_fresh_plan_stmt(sql: str) -> str:
        """PL/pgSQL ``EXECUTE`` of ``sql`` (planned at every execution, never
        cached), dollar-quoted with a tag that does not occur in ``sql``."""
        return f"EXECUTE {pg_dollar_quote(sql, '__mv_q')};"

    def _cols_have_nonbinary_collation(self, col_names_lower: Set[str]) -> bool:
        """Whether any column in ``col_names_lower`` on any trigger source uses a
        collation with spelling variants (where distinct/group/min/max tie-breaking
        depends on scan order)."""
        if not col_names_lower:
            return False
        for t_name in self._trigger_sources():
            ts = self._schemas_lower.get(t_name.lower())
            if ts is None:
                continue
            for c in ts.columns.values():
                if c.name.lower() not in col_names_lower:
                    continue
                coll = (c.collation or "").upper()
                if self.dialect == Dialect.SQLITE:
                    if coll and coll != "BINARY":
                        return True
                elif self.dialect == Dialect.MYSQL:
                    if coll:
                        if mysql_collation_has_spelling_variants(coll):
                            return True
                    else:
                        try:
                            dt = sqlglot_exp.DataType.build(c.data_type, dialect="mysql")
                        except Exception:
                            return True
                        if dt.this in sqlglot_exp.DataType.TEXT_TYPES:
                            return True
        return False

    def _scope_order_keys_cover_every_pk(
        self,
        scope: sqlglot_exp.Expr,
        keys: Sequence[sqlglot_exp.Expr],
        *,
        is_root: bool = False,
        cte_names: Optional[Set[str]] = None,
    ) -> bool:
        """Whether ``keys`` form a total order over every base table in ``scope``'s
        own FROM/JOIN clause (falling back to False for CTEs, derived tables,
        keyless tables, or SQLite tables whose PK column is nullable)."""
        if (
            is_root
            and not self.view.has_cte
            and not self.view.has_subquery_in_from
            and not self.view.has_compound_set_op
        ):
            return self._order_keys_cover_every_primary_key(keys)
        if not isinstance(scope, sqlglot_exp.Select):
            return False
        sources: List[sqlglot_exp.Table] = []
        from_clause = scope.args.get("from_") or scope.args.get("from")
        if isinstance(from_clause, sqlglot_exp.From):
            src = from_clause.this
            if not isinstance(src, sqlglot_exp.Table):
                return False
            sources.append(src)
        for join in scope.args.get("joins") or ():
            if not isinstance(join, sqlglot_exp.Join) or not isinstance(join.this, sqlglot_exp.Table):
                return False
            sources.append(join.this)
        if not sources:
            return False
        key_cols = [k for k in keys if isinstance(k, sqlglot_exp.Column)]
        single = len(sources) == 1
        for tbl in sources:
            t_low = tbl.name.lower()
            if cte_names and t_low in cte_names:
                return False
            ts = self._schemas_lower.get(t_low)
            if ts is None:
                return False
            cols_by_low = {c.name.lower(): c for c in ts.columns.values()}
            pk_cols = [c.name.lower() for c in ts.columns.values() if c.primary_key]
            if not pk_cols:
                pk_cols = [c.lower() for c in ts.pk_columns]
            if not pk_cols:
                return False
            if self.dialect == Dialect.SQLITE and not all(
                (cd := cols_by_low.get(pk)) is not None and (cd.is_rowid_alias or cd.not_null)
                for pk in pk_cols
            ):
                return False
            alias_low = (tbl.alias_or_name or tbl.name).lower()
            covered = {
                kc.name.lower()
                for kc in key_cols
                if (not kc.table and single) or kc.table.lower() == alias_low
            }
            if not all(pk in covered for pk in pk_cols):
                return False
        return True

    @staticmethod
    def _is_one_row_aggregate_select(sel: sqlglot_exp.Select) -> bool:
        """Whether ``sel`` is an ungrouped aggregate SELECT (returns at most 1 row)."""
        if sel.args.get("group") is not None:
            return False
        if sel.find(sqlglot_exp.Window) is not None:
            return False
        for expr in sel.expressions:
            for agg in expr.find_all(sqlglot_exp.AggFunc):
                if agg.find_ancestor(sqlglot_exp.Select) is sel:
                    return True
        return False

    @staticmethod
    def _distinct_setop_order_is_total(
        setop: sqlglot_exp.SetOperation,
        order_keys: Sequence[sqlglot_exp.Expr],
    ) -> bool:
        """Whether ``order_keys`` cover every output column of a distinct set
        operation (``UNION`` / ``INTERSECT`` / ``EXCEPT`` without ``ALL``), so no
        two distinct output rows can tie on ``ORDER BY``."""
        if not setop.args.get("distinct"):
            return False
        # Find the leftmost leaf SELECT to know output arity and column names.
        left: Optional[sqlglot_exp.Expr] = setop.this
        while isinstance(left, sqlglot_exp.SetOperation):
            left = left.this
        if not isinstance(left, sqlglot_exp.Select) or not left.expressions:
            return False
        if any(isinstance(e, sqlglot_exp.Star) or e.find(sqlglot_exp.Star) is not None for e in left.expressions):
            return False
        arity = len(left.expressions)
        name_to_pos: dict[str, int] = {}
        for idx, expr in enumerate(left.expressions, start=1):
            alias = expr.alias_or_name
            if alias:
                name_to_pos.setdefault(alias.lower(), idx)
        covered: Set[int] = set()
        for k in order_keys:
            if isinstance(k, sqlglot_exp.Literal) and k.is_int:
                pos = int(k.this)
                if 1 <= pos <= arity:
                    covered.add(pos)
            elif isinstance(k, sqlglot_exp.Column) and not k.table:
                pos = name_to_pos.get(k.name.lower())
                if pos is not None:
                    covered.add(pos)
        return len(covered) == arity

    def _window_is_order_sensitive(
        self,
        win: sqlglot_exp.Window,
        sg_d: str,
        cte_names: Set[str],
        root_ast: sqlglot_exp.Expr,
    ) -> bool:
        """Whether ``win`` can produce different values under a different scan
        order among equal-``ORDER BY`` peers."""
        # Tie-insensitive ranking/aggregate functions without a ROWS frame do not
        # depend on scan order among equal-ORDER BY peers.
        _TIE_INSENSITIVE_WIN_FUNCS = frozenset(
            {"RANK", "DENSE_RANK", "PERCENT_RANK", "CUME_DIST", "COUNT", "MIN", "MAX"}
        )
        spec = win.args.get("spec")
        has_rows_frame = isinstance(spec, sqlglot_exp.WindowSpec) and (
            (spec.args.get("kind") or "").upper() == "ROWS"
        )
        func: Optional[sqlglot_exp.Expr] = win.this if isinstance(win.this, sqlglot_exp.Expr) else None
        while isinstance(func, (sqlglot_exp.Filter, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls)):
            func = func.this if isinstance(func.this, sqlglot_exp.Expr) else None
        fname = call_name(func, sg_d) if func is not None else ""
        if not has_rows_frame and fname in _TIE_INSENSITIVE_WIN_FUNCS:
            return False
        enclosing_sel = win.find_ancestor(sqlglot_exp.Select)
        if not isinstance(enclosing_sel, sqlglot_exp.Select):
            return True
        keys: List[sqlglot_exp.Expr] = [
            p for p in (win.args.get("partition_by") or ()) if isinstance(p, sqlglot_exp.Expr)
        ]
        order_node = win.args.get("order")
        if isinstance(order_node, sqlglot_exp.Order):
            keys.extend(
                o.this
                for o in order_node.expressions
                if isinstance(o, sqlglot_exp.Ordered) and isinstance(o.this, sqlglot_exp.Expr)
            )
        if not keys:
            return True
        return not self._scope_order_keys_cover_every_pk(
            enclosing_sel, keys, is_root=(enclosing_sel is root_ast), cte_names=cte_names
        )

    def _tier3_needs_scan_order_watch(self) -> bool:
        """Whether this tier-3 view is NOT proven order-insensitive on SQLite or
        MySQL/MariaDB (or explicitly reads SQLite's implicit rowid).

        Order-insensitive tier-3 views (e.g. ``SELECT g, COUNT(*) FROM t GROUP BY g
        UNION ALL SELECT -1, 0`` over binary/integer columns, ``SELECT COUNT(g)
        FROM t LIMIT 1``, tie-insensitive ``RANK() OVER (ORDER BY v)``, or
        totally-ordered ``ROW_NUMBER() OVER (ORDER BY id)``) do not depend on
        physical or index scan order and must keep their narrow referenced-column
        UPDATE guards so updates to unreferenced indexed columns stay O(1).
        """
        if self.dialect == Dialect.POSTGRES:
            return False
        if self.dialect == Dialect.SQLITE and self._named_implicit_rowids():
            return True
        if self.view.unclassified_functions:
            return True
        q_ast = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        if q_ast is None:
            return True
        sg_d = _sqlglot_dialect(self.dialect)
        native_aggs = self._native_aggregate_names()
        cte_names: Set[str] = {
            cte.alias.lower() for cte in q_ast.find_all(sqlglot_exp.CTE) if cte.alias
        }
        _ORDER_SENSITIVE_FLOAT_AGG_NAMES = frozenset(
            {"TOTAL", "VAR_POP", "VAR_SAMP", "VARIANCE", "STD", "STDDEV", "STDDEV_POP", "STDDEV_SAMP"}
        )
        # 1. Unordered order-sensitive aggregates, opaque/custom aggregates, or
        #    SUM/AVG/TOTAL/VAR/STDDEV (float/overflow order-sensitive) in any
        #    SELECT scope, judging each scope against its own FROM tables.
        for sel in q_ast.find_all(sqlglot_exp.Select):
            is_root_sel = sel is q_ast
            scopes: List[sqlglot_exp.Expr] = list(sel.expressions)
            having = sel.args.get("having")
            if isinstance(having, sqlglot_exp.Expr):
                scopes.append(having)
            for scope_expr in scopes:
                for call in iter_unordered_order_sensitive_calls(
                    scope_expr,
                    lambda keys, _call=None, _sel=sel, _root=is_root_sel: self._scope_order_keys_cover_every_pk(
                        _sel, keys, is_root=_root, cte_names=cte_names
                    ),
                    native_aggs,
                    sg_d,
                ):
                    if call_name(call, sg_d) not in _ALGEBRAIC_AGGREGATE_NAMES:
                        return True
                for agg in scope_expr.find_all(
                    sqlglot_exp.Sum,
                    sqlglot_exp.Avg,
                    sqlglot_exp.Variance,
                    sqlglot_exp.VariancePop,
                    sqlglot_exp.Stddev,
                    sqlglot_exp.StddevPop,
                    sqlglot_exp.StddevSamp,
                    sqlglot_exp.Anonymous,
                ):
                    if not isinstance(agg, sqlglot_exp.Anonymous) or call_name(agg, sg_d) in _ORDER_SENSITIVE_FLOAT_AGG_NAMES:
                        return True
        # 2. Order-sensitive window functions (skip tie-insensitive windows like
        #    RANK() without a ROWS frame and windows totally ordered by PK).
        for win in q_ast.find_all(sqlglot_exp.Window):
            if self._window_is_order_sensitive(win, sg_d, cte_names, q_ast):
                return True
        # 3. LIMIT / OFFSET / FETCH where scan order can reach the result:
        #    skip EXISTS (... LIMIT 1), one-row ungrouped aggregates, and
        #    distinct set-operations whose ORDER BY covers every output column.
        for lim in q_ast.find_all(sqlglot_exp.Limit, sqlglot_exp.Offset, sqlglot_exp.Fetch):
            parent = lim.parent
            if not isinstance(parent, sqlglot_exp.Expr):
                return True
            subq = parent.parent
            if isinstance(subq, sqlglot_exp.Exists) or (
                isinstance(subq, sqlglot_exp.Subquery) and isinstance(subq.parent, sqlglot_exp.Exists)
            ):
                continue
            if isinstance(parent, sqlglot_exp.Select) and self._is_one_row_aggregate_select(parent):
                continue
            order_node = parent.args.get("order")
            if not isinstance(order_node, sqlglot_exp.Order):
                return True
            order_keys = [
                o.this
                for o in order_node.expressions
                if isinstance(o, sqlglot_exp.Ordered) and isinstance(o.this, sqlglot_exp.Expr)
            ]
            if not order_keys:
                return True
            if isinstance(parent, sqlglot_exp.SetOperation):
                if not self._distinct_setop_order_is_total(parent, order_keys):
                    return True
            elif not self._scope_order_keys_cover_every_pk(
                parent, order_keys, is_root=(parent is q_ast), cte_names=cte_names
            ):
                return True
        # 4. Non-binary collation on columns actually read by DISTINCT, non-ALL
        #    set operations (including nested set-op arms and derived tables),
        #    GROUP BY (resolving ordinals and aliases), MIN, or MAX.
        tie_exprs: List[sqlglot_exp.Expr] = []
        for sel in q_ast.find_all(sqlglot_exp.Select):
            if sel.args.get("distinct") is not None:
                tie_exprs.extend(sel.expressions)
            grp = sel.args.get("group")
            if isinstance(grp, sqlglot_exp.Group):
                alias_map: dict[str, sqlglot_exp.Expr] = {
                    e.alias.lower(): e.this
                    for e in sel.expressions
                    if isinstance(e, sqlglot_exp.Alias) and e.alias and isinstance(e.this, sqlglot_exp.Expr)
                }
                for ge in grp.expressions:
                    if isinstance(ge, sqlglot_exp.Literal) and ge.is_int:
                        pos = int(ge.this)
                        if 1 <= pos <= len(sel.expressions):
                            tie_exprs.append(sel.expressions[pos - 1])
                            continue
                    if isinstance(ge, sqlglot_exp.Column) and not ge.table and ge.name.lower() in alias_map:
                        tie_exprs.append(alias_map[ge.name.lower()])
                    tie_exprs.append(ge)
        for agg in q_ast.find_all(sqlglot_exp.Min, sqlglot_exp.Max):
            if isinstance(agg.this, sqlglot_exp.Expr):
                tie_exprs.append(agg.this)
        for setop in q_ast.find_all(sqlglot_exp.Union, sqlglot_exp.Intersect, sqlglot_exp.Except):
            if setop.args.get("distinct"):
                for arm in (setop.this, setop.expression):
                    if isinstance(arm, sqlglot_exp.Expr):
                        for arm_sel in arm.find_all(sqlglot_exp.Select):
                            tie_exprs.extend(arm_sel.expressions)
        if tie_exprs:
            tie_cols: Set[str] = set()
            has_star = False
            for te in tie_exprs:
                if te.find(sqlglot_exp.Collate) is not None:
                    return True
                if isinstance(te, sqlglot_exp.Star) or te.find(sqlglot_exp.Star) is not None:
                    has_star = True
                for col in te.find_all(sqlglot_exp.Column):
                    tie_cols.add(col.name.lower())
            if has_star:
                for col in q_ast.find_all(sqlglot_exp.Column):
                    tie_cols.add(col.name.lower())
                if not tie_cols:
                    for t_name in self._trigger_sources():
                        ts = self._schemas_lower.get(t_name.lower())
                        if ts is not None:
                            tie_cols.update(c.lower() for c in ts.columns)
            if self._cols_have_nonbinary_collation(tie_cols):
                return True
        return False

    def _tier3_scan_order_columns(self, base_t: str) -> List[str]:
        """Columns whose UPDATE can change the physical or index scan order of
        ``base_t`` on SQLite or MySQL/MariaDB without touching a column read by
        the view: the primary key, SQLite's implicit rowid (when there is no
        rowid alias), and every column referenced by an index key or partial-index
        WHERE predicate. Every view naming an implicit rowid that VACUUM may
        renumber is a full refresh, so this list is also what makes
        ``UPDATE t SET rowid = ...`` maintain a view that reads that rowid.

        PostgreSQL uses statement-level triggers without column guards, so it
        needs no scan-order column list.
        """
        if not self._tier3_needs_scan_order_watch():
            return []
        ts = self._schemas_lower.get(base_t.lower())
        if ts is None:
            return []
        by_lower = {name.lower(): name for name in ts.columns}
        cols = [c.name for c in ts.columns.values() if c.primary_key] + list(ts.pk_columns)
        for ix in ts.indexes:
            cols += [col for entry in ix.columns for col in self._sqlite_index_entry_columns(entry, ts)]
            if ix.where_clause:
                try:
                    where = parse_sql_ast(ix.where_clause, dialect=self.dialect)
                except Exception:
                    # Unparsed predicate: watch every column (an over-approximation
                    # costs only refreshes), and still add the implicit rowid below.
                    cols += list(ts.columns)
                    continue
                if where is not None:
                    cols += [
                        by_lower[c.name.lower()]
                        for c in where.find_all(sqlglot_exp.Column)
                        if c.name.lower() in by_lower
                    ]
        if (
            self.dialect == Dialect.SQLITE
            and not ts.without_rowid
            and not any(c.is_rowid_alias for c in ts.columns.values())
        ):
            cols += [a for a in ("rowid", "_rowid_", "oid") if a not in by_lower][:1]
        return list(dict.fromkeys(by_lower.get(c.lower(), c) for c in cols))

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
                if bi > 0:
                    # The token splitter leaves a set-operator quantifier (``EXCEPT ALL``,
                    # ``INTERSECT DISTINCT``, ``UNION DISTINCT``) at the head of the next arm.
                    # Only the arm's column types matter here (ops are not consulted), so drop it.
                    b_raw = re.sub(r"^(?:ALL|DISTINCT)\s+(?=\(|SELECT\b|WITH\b|VALUES\b|TABLE\b)", "", b_raw, flags=re.IGNORECASE)
                b_clean = _unwrap_outer_parens(b_raw, dialect=self.dialect)
                if with_prefix and not re.match(r"^\s*WITH\b", b_clean, flags=re.IGNORECASE):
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
        has_unexpanded_star = any(
            it.raw_expr.strip() == "*" or it.raw_expr.strip().endswith(".*")
            for it in self.view.select_items
        )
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
                sqlite_scan_order_columns=self._tier3_scan_order_columns(ref_table),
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

