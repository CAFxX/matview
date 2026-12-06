"""Tier 3: Universal atomic query refresh rules."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
from sqlglot import exp as sqlglot_exp
from sqlglot.errors import SqlglotError

from .._host import MixinHost
from ..dialects.pg_statement import PgStatementBracket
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
from ..name_binding import pg_dollar_quote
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
    _set_operation_arm_tree,
    _extract_verbatim_cte_or_subquery_sql,
    _is_simple_column_expr,
    _parse_single_agg_expr,
    _parse_single_create_view_stmt,
    _pg_default_function_col_name,
    _split_top_level,
    _unquote_ident,
    _unwrap_outer_parens,
    build_create_view_sql,
    build_insert_select_sql,
    build_select_sql,
    parse_sql_ast,
    parse_view_ast,
    quote_sql_identifier,
)


_AstCol = Tuple[
    str,
    Optional[str],
    Optional[TableSchema],
    Optional[sqlglot_exp.Expr],
    bool,
    Tuple[Any, ...],
]


class Tier3Mixin(MixinHost):
    @staticmethod
    def _pg_execute_fresh_plan_stmt(sql: str) -> str:
        """PL/pgSQL ``EXECUTE`` of ``sql`` (planned at every execution, never
        cached), dollar-quoted with a tag that does not occur in ``sql``."""
        return f"EXECUTE {pg_dollar_quote(sql, '__mv_q')};"

    def _resolve_select_star_columns(
        self,
        node_or_sql: Any = None,
        cte_env: Optional[Dict[str, sqlglot_exp.CTE]] = None,
        seen_ctes: Optional[Set[str]] = None,
        *,
        allow_unnamed: bool = False,
    ) -> Optional[List[Any]]:
        """Recursively resolve ordered
        ``(col_name, qual_hint, base_ts, raw_ast_expr, is_quoted, alt_cols)``
        for any SELECT / Subquery / SetOperation AST, expanding ``*`` and
        ``alias.*`` against CTEs, derived tables, ``JOIN ... USING``,
        ``NATURAL JOIN``, and base tables."""
        sg_d = _sqlglot_dialect(self.dialect)
        if node_or_sql is None:
            raw_sql = self.view.raw_select_sql.strip()
            try:
                root_node: Any = parse_sql_ast(raw_sql, dialect=self.dialect)
            except SqlglotError:
                return None
        elif isinstance(node_or_sql, str):
            try:
                root_node = parse_sql_ast(node_or_sql.strip(), dialect=self.dialect)
            except SqlglotError:
                return None
        else:
            root_node = node_or_sql

        def _col_key(cn: str, is_q: bool) -> str:
            return cn if (self.dialect == Dialect.POSTGRES and is_q) else cn.lower()

        def _resolve_ast_output_cols(
            node: Any,
            cur_cte_env: Dict[str, sqlglot_exp.CTE],
            cur_seen_ctes: Set[str],
            depth: int = 0,
            allow_un: bool = False,
        ) -> Optional[List[_AstCol]]:
            if depth > 32 or node is None:
                return None
            if isinstance(node, sqlglot_exp.Subquery):
                ta = node.args.get("alias")
                renames = (
                    [(c.name, bool(isinstance(c, sqlglot_exp.Identifier) and c.quoted)) for c in ta.columns if c.name]
                    if isinstance(ta, sqlglot_exp.TableAlias) and ta.columns
                    else []
                )
                inner_cols = _resolve_ast_output_cols(
                    node.this,
                    cur_cte_env,
                    cur_seen_ctes,
                    depth + 1,
                    allow_un=allow_un or bool(renames),
                )
                if inner_cols is None:
                    return None
                if renames:
                    if len(renames) > len(inner_cols):
                        return None
                    renamed: List[_AstCol] = []
                    for idx_c, (cn, qh, bts, rex, iq, alts) in enumerate(inner_cols):
                        if idx_c < len(renames):
                            eff_name, eff_q = renames[idx_c]
                        else:
                            eff_name, eff_q = cn, iq
                        if not eff_name and not allow_un:
                            return None
                        renamed.append((eff_name, qh, bts, rex, eff_q, alts))
                    return renamed
                if not allow_un and any(not cn for cn, _, _, _, _, _ in inner_cols):
                    return None
                return inner_cols

            local_ctes = dict(cur_cte_env)
            w_node = node.args.get("with_") or node.args.get("with") if hasattr(node, "args") else None
            if isinstance(w_node, sqlglot_exp.With):
                for cte_n in w_node.expressions or ():
                    if isinstance(cte_n, sqlglot_exp.CTE):
                        cn = (cte_n.alias_or_name or "").lower()
                        if cn:
                            local_ctes[cn] = cte_n

            if isinstance(node, sqlglot_exp.SetOperation):
                leaves, _ = _set_operation_arm_tree(node)
                if not leaves:
                    return None
                return _resolve_ast_output_cols(
                    leaves[0], local_ctes, cur_seen_ctes, depth + 1, allow_un=allow_un
                )

            if not isinstance(node, sqlglot_exp.Select):
                return None

            # Collect FROM + JOIN sources in order, tracking JOIN ... USING and NATURAL JOIN.
            sources: List[Tuple[str, str, str, Optional[List[_AstCol]], List[str], bool]] = []

            def _resolve_from_rel(rel: Any) -> Tuple[str, str, str, Optional[List[_AstCol]]]:
                if isinstance(rel, sqlglot_exp.Subquery):
                    r_alias = rel.alias or ""
                    r_cols = _resolve_ast_output_cols(
                        rel, local_ctes, cur_seen_ctes, depth + 1, allow_un=allow_un
                    )
                    if r_cols is not None and r_alias:
                        r_cols_aliased: List[_AstCol] = [
                            (cn, r_alias, bts, (rex if not cn else None), iq, ())
                            for cn, _qh, bts, rex, iq, _alts in r_cols
                        ]
                        return r_alias, "", "", r_cols_aliased
                    return r_alias, "", "", r_cols
                if isinstance(rel, sqlglot_exp.Table):
                    r_tname = rel.name or ""
                    r_db = rel.db or ""
                    r_alias = rel.alias or r_tname
                    r_low = r_tname.lower()
                    ta_rel = rel.args.get("alias")
                    outer_renames = (
                        [(c.name, bool(isinstance(c, sqlglot_exp.Identifier) and c.quoted)) for c in ta_rel.columns if c.name]
                        if isinstance(ta_rel, sqlglot_exp.TableAlias) and ta_rel.columns
                        else []
                    )
                    r_cols_t: Optional[List[_AstCol]] = None
                    if not r_db and r_low in local_ctes:
                        if r_low in cur_seen_ctes:
                            return r_alias, r_tname, r_db, None
                        cte_def = local_ctes[r_low]
                        cte_ta = cte_def.args.get("alias")
                        cte_renames = (
                            [(c.name, bool(isinstance(c, sqlglot_exp.Identifier) and c.quoted)) for c in cte_ta.columns if c.name]
                            if isinstance(cte_ta, sqlglot_exp.TableAlias) and cte_ta.columns
                            else []
                        )
                        cte_cols = _resolve_ast_output_cols(
                            cte_def.this,
                            local_ctes,
                            cur_seen_ctes | {r_low},
                            depth + 1,
                            allow_un=bool(cte_renames or outer_renames),
                        )
                        if cte_cols is not None:
                            if len(cte_renames) > len(cte_cols):
                                return r_alias, r_tname, r_db, None
                            r_cols_t = [
                                (
                                    cte_renames[i][0] if i < len(cte_renames) else cn,
                                    r_alias or r_tname,
                                    None,
                                    None,
                                    cte_renames[i][1] if i < len(cte_renames) else iq,
                                    (),
                                )
                                for i, (cn, _qh, _bts, _rex, iq, _alts) in enumerate(cte_cols)
                            ]
                    else:
                        ts_rel = self._schemas_lower.get(r_low)
                        if ts_rel is not None:
                            r_cols_t = [
                                (
                                    c_def.name,
                                    r_alias or r_tname,
                                    ts_rel,
                                    None,
                                    c_def.name != c_def.name.lower(),
                                    (),
                                )
                                for c_def in ts_rel.columns.values()
                            ]
                    if r_cols_t is not None and outer_renames:
                        if len(outer_renames) > len(r_cols_t):
                            return r_alias, r_tname, r_db, None
                        r_cols_t = [
                            (
                                outer_renames[i][0] if i < len(outer_renames) else cn,
                                qh,
                                bts,
                                rex,
                                outer_renames[i][1] if i < len(outer_renames) else iq,
                                alts,
                            )
                            for i, (cn, qh, bts, rex, iq, alts) in enumerate(r_cols_t)
                        ]
                    if r_cols_t is not None and any(not cn for cn, _, _, _, _, _ in r_cols_t):
                        return r_alias, r_tname, r_db, None
                    return r_alias, r_tname, r_db, r_cols_t
                return (getattr(rel, "alias", "") or ""), "", "", None

            from_node = node.args.get("from_") or node.args.get("from")
            if from_node is not None and from_node.this is not None:
                ra, rt, rdb, rc = _resolve_from_rel(from_node.this)
                sources.append((ra, rt, rdb, rc, [], False))
            for jn in node.args.get("joins") or ():
                if jn.this is not None:
                    ra, rt, rdb, rc = _resolve_from_rel(jn.this)
                    u_cols = [
                        (u.name if hasattr(u, "name") else str(u)).strip()
                        for u in (jn.args.get("using") or ())
                        if (u.name if hasattr(u, "name") else str(u)).strip()
                    ]
                    is_nat = str(jn.args.get("method") or "").upper() == "NATURAL"
                    sources.append((ra, rt, rdb, rc, u_cols, is_nat))

            def _expand_all_sources_star() -> Optional[List[_AstCol]]:
                if not sources or any(rc is None for _ra, _rt, _rdb, rc, _uc, _nat in sources):
                    return None
                acc: List[_AstCol] = list(sources[0][3] or ())
                for _ra, _rt, _rdb, rc, u_cols, is_nat in sources[1:]:
                    right_cols = list(rc or ())
                    eff_u = list(u_cols)
                    if is_nat and not eff_u:
                        right_keys = {_col_key(item[0], item[4]) for item in right_cols}
                        eff_u = [item[0] for item in acc if _col_key(item[0], item[4]) in right_keys]
                    if eff_u:
                        by_key_left: Dict[str, _AstCol] = {}
                        for item in acc:
                            by_key_left.setdefault(_col_key(item[0], item[4]), item)
                        by_key_right: Dict[str, _AstCol] = {}
                        for item in right_cols:
                            by_key_right.setdefault(_col_key(item[0], item[4]), item)
                        u_keys: List[str] = []
                        for u_name in eff_u:
                            uk = u_name if (self.dialect == Dialect.POSTGRES and u_name in by_key_left) else u_name.lower()
                            u_keys.append(uk)
                        u_set = set(u_keys)
                        coalesced: List[_AstCol] = []
                        for uk in u_keys:
                            if uk in by_key_left:
                                l_it = by_key_left[uk]
                                r_it = by_key_right.get(uk)
                                merged_alts = l_it[5] + ((r_it,) if r_it is not None else ())
                                coalesced.append((l_it[0], l_it[1], l_it[2], l_it[3], l_it[4], merged_alts))
                        left_rest = [item for item in acc if _col_key(item[0], item[4]) not in u_set]
                        right_rest = [item for item in right_cols if _col_key(item[0], item[4]) not in u_set]
                        acc = coalesced + left_rest + right_rest
                    else:
                        acc.extend(right_cols)
                return acc

            out_cols: List[_AstCol] = []
            for proj in node.expressions or ():
                if isinstance(proj, sqlglot_exp.Star):
                    if proj.args.get("except_") or proj.args.get("replace") or proj.args.get("rename"):
                        return None
                    exp_all = _expand_all_sources_star()
                    if exp_all is None:
                        return None
                    out_cols.extend(exp_all)
                elif isinstance(proj, sqlglot_exp.Column) and isinstance(proj.this, sqlglot_exp.Star):
                    if proj.this.args.get("except_") or proj.this.args.get("replace") or proj.this.args.get("rename"):
                        return None
                    q_low = (proj.table or "").lower()
                    q_db_low = (proj.db or "").lower()
                    matched_rc: Optional[List[_AstCol]] = None
                    for ra, rt, rdb, rc, _uc, _nat in sources:
                        if q_db_low and rdb.lower() != q_db_low:
                            continue
                        if ra.lower() == q_low or (not ra and rt.lower() == q_low) or (q_db_low and rt.lower() == q_low):
                            matched_rc = rc
                            break
                    if matched_rc is None:
                        return None
                    out_cols.extend(matched_rc)
                else:
                    c_name = ""
                    is_q = False
                    if isinstance(proj, sqlglot_exp.Alias) and proj.alias:
                        c_name = proj.alias
                        al_n = proj.args.get("alias")
                        is_q = bool(isinstance(al_n, sqlglot_exp.Identifier) and al_n.quoted)
                    elif isinstance(proj, sqlglot_exp.Column) and proj.name:
                        c_name = proj.name
                        is_q = bool(isinstance(proj.this, sqlglot_exp.Identifier) and proj.this.quoted)
                    elif self.dialect == Dialect.POSTGRES:
                        c_name = _pg_default_function_col_name(proj, proj.sql(sg_d)) or ""
                    if not c_name and not allow_un:
                        return None
                    out_cols.append((c_name, None, None, proj, is_q, ()))
            return out_cols

        return _resolve_ast_output_cols(
            root_node,
            dict(cte_env) if cte_env else {},
            set(seen_ctes) if seen_ctes else set(),
            0,
            allow_un=allow_unnamed,
        )

    def _compile_tier3_atomic_sync(self) -> MaterializedViewPlan:
        view_name = self.view.view_name
        mv_table = self._backing_table_name()
        col_defs_sql: List[str] = []
        user_columns: List[str] = []

        extra_auto_cols = self._auto_backing_extra_index_cols()
        indexed_cols_lower = self._indexed_column_names_lower(extra_auto_cols)

        sg_d = _sqlglot_dialect(self.dialect)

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
                b_sqls = [leaf.sql(sg_d) for leaf in leaf_nodes]
            with_node = q_ast.args.get("with_") or q_ast.args.get("with")
            with_prefix = (
                with_node.sql(sg_d) + " "
                if isinstance(with_node, sqlglot_exp.With)
                else ""
            )
            top_ctes_so: Dict[str, sqlglot_exp.CTE] = {}
            if isinstance(with_node, sqlglot_exp.With):
                for cte_n in with_node.expressions or ():
                    if isinstance(cte_n, sqlglot_exp.CTE) and cte_n.alias_or_name:
                        top_ctes_so[cte_n.alias_or_name.lower()] = cte_n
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
                if any(it.raw_expr.strip() == "*" or it.raw_expr.strip().endswith(".*") for it in bs.select_items):
                    try:
                        b_ast = parse_sql_ast(b_clean, dialect=self.dialect)
                    except SqlglotError:
                        b_ast = None
                    ast_cols = (
                        self._resolve_select_star_columns(b_ast, top_ctes_so, set(), allow_unnamed=(bi > 0))
                        if b_ast is not None
                        else None
                    )
                    if not ast_cols:
                        return None
                    seen_names_key: Set[str] = set()
                    exp_items: List[SelectItem] = []
                    for ci, (cn, qh, bts, rex, iq, _alts) in enumerate(ast_cols):
                        ck = cn if (self.dialect == Dialect.POSTGRES and iq) else cn.lower()
                        if bi == 0:
                            if not cn or ck in seen_names_key:
                                return None
                            eff_alias = cn
                        else:
                            if not cn or ck in seen_names_key:
                                eff_alias = f"__mv_arm_{bi}_{ci}"
                                ck = eff_alias
                            else:
                                eff_alias = cn
                        seen_names_key.add(ck)
                        if rex is not None:
                            raw_e = (rex.this if isinstance(rex, sqlglot_exp.Alias) else rex).sql(sg_d).strip()
                        elif qh:
                            raw_e = f"{self._q(qh)}.{self._q(cn)}"
                        else:
                            raw_e = self._q(cn)
                        exp_items.append(
                            SelectItem(
                                raw_expr=raw_e,
                                alias=eff_alias,
                                is_aggregate=False,
                                source_col=cn if bts is not None else None,
                            )
                        )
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
                and all(
                    not any(it.raw_expr.strip() == "*" or it.raw_expr.strip().endswith(".*") for it in bs.select_items)
                    for bs in expanded_bs
                )
            ):
                return expanded_bs, arm_tree
            return None

        col_types_by_pos: List[str] = []
        native_types_map = dict(self.view.native_result_types) if self.view.native_result_types else {}
        try:
            outer_ast_for_star = parse_sql_ast(self.view.raw_select_sql.strip(), dialect=self.dialect)
        except SqlglotError:
            outer_ast_for_star = None
        has_ast_star = False
        if isinstance(outer_ast_for_star, sqlglot_exp.Select):
            has_ast_star = any(
                isinstance(p, sqlglot_exp.Star)
                or (isinstance(p, sqlglot_exp.Column) and isinstance(p.this, sqlglot_exp.Star))
                for p in (outer_ast_for_star.expressions or ())
            )
        has_any_star = has_ast_star or any(
            it.raw_expr.strip() == "*" or it.raw_expr.strip().endswith(".*")
            for it in self.view.select_items
        )

        def _infer_single_ast_col_type(col_entry: _AstCol) -> str:
            cn, qh, bts, rex, _iq, alts = col_entry
            if self.dialect == Dialect.SQLITE:
                return "BLOB"
            if rex is not None:
                inner_e = rex.this if isinstance(rex, sqlglot_exp.Alias) else rex
                dt_base = self._infer_expr_storage_type(
                    SelectItem(
                        raw_expr=inner_e.sql(sg_d).strip(),
                        alias=cn,
                        is_aggregate=False,
                    )
                )
            elif bts is not None:
                c_match = next(
                    (cd for cd in bts.columns.values() if cd.name == cn),
                    None,
                ) or next(
                    (cd for cd in bts.columns.values() if cd.name.lower() == cn.lower()),
                    None,
                )
                dt_base = (
                    self._normalize_dialect_type(c_match.data_type)
                    if c_match is not None
                    else self._float_type()
                )
            else:
                qual_ref = f"{self._q(qh)}.{self._q(cn)}" if qh else self._q(cn)
                cte_dt = (
                    self._infer_cte_or_subquery_col_type(qual_ref)
                    or (self._infer_cte_or_subquery_col_type(cn) if qh else None)
                )
                dt_base = (
                    cte_dt
                    if cte_dt is not None
                    else self._infer_expr_storage_type(
                        SelectItem(raw_expr=qual_ref, alias=cn, is_aggregate=False)
                    )
                )
            if alts:
                alt_types = [dt_base] + [_infer_single_ast_col_type(a) for a in alts]
                return self._common_storage_type(alt_types)
            return dt_base

        if has_any_star:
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
                        dt = native_types_map.get(fb_it.alias.lower()) or m_ctx.primary_schema.columns[fb_it.alias].data_type
                        if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT" and fb_it.alias.lower() in indexed_cols_lower:
                            dt = "VARCHAR(255)"
                        col_types_by_pos.append(dt)
                        col_defs_sql.append(f"{self._q(fb_it.alias)} {dt}")
                    setop_star_done = True
            if not setop_star_done:
                ast_resolved = (
                    self._resolve_select_star_columns(outer_ast_for_star)
                    if outer_ast_for_star is not None
                    else None
                )
                if ast_resolved:
                    seen_out_key: Set[str] = set()
                    for col_entry in ast_resolved:
                        cn, _qh, _bts, _rex, iq, _alts = col_entry
                        out_k = cn if (self.dialect == Dialect.POSTGRES and iq) else cn.lower()
                        if out_k in seen_out_key:
                            raise UnsupportedMaterializedViewError(
                                f"View '{view_name}' expands SELECT * to duplicate output column name "
                                f"'{cn}'; list and alias the output columns explicitly."
                            )
                        seen_out_key.add(out_k)
                        out_col_name = (
                            f'"{cn.replace(chr(34), chr(34) * 2)}"'
                            if (self.dialect == Dialect.POSTGRES and iq and cn != cn.lower())
                            else cn
                        )
                        user_columns.append(out_col_name)
                        if self.dialect == Dialect.SQLITE:
                            dt = "BLOB"
                        elif cn.lower() in native_types_map:
                            dt = native_types_map[cn.lower()]
                        else:
                            dt = _infer_single_ast_col_type(col_entry)
                        if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT" and cn.lower() in indexed_cols_lower:
                            dt = "VARCHAR(255)"
                        col_types_by_pos.append(dt)
                        col_defs_sql.append(f"{self._q(out_col_name)} {dt}")
                else:
                    raise UnsupportedMaterializedViewError(
                        f"View '{view_name}' uses SELECT * over a source or unnamed expression whose "
                        "output columns cannot be expanded statically; list the output columns explicitly."
                    )
        else:
            # For top-level compound set operations (e.g. UNION ALL ... ORDER BY / LIMIT,
            # keyless UNION ALL, or multi-branch INTERSECT/EXCEPT), widen each column's
            # storage type across all branches rather than using only branch 0.
            setop_col_types: Optional[List[str]] = None
            try:
                parsed = _parse_and_expand_setop_branches()
            except UnsupportedMaterializedViewError:
                raise
            except Exception:
                parsed = None
            if parsed is not None and len(parsed[0][0].select_items) == len(self.view.select_items):
                parsed_bs, parsed_tree = parsed
                m_ctx = self._union_all_common_ctx(parsed_bs, parsed_tree)
                if m_ctx.primary_schema:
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
                if self.dialect == Dialect.MYSQL and col_type.upper() == "TEXT" and item.alias.lower() in indexed_cols_lower:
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

        raw_query = self._rewrite_sqlite_total_in_sql(self.view.raw_select_sql.strip().rstrip(";"))
        raw_query = self._mysql_inject_big_result_if_needed(raw_query)
        q_user_columns = [self._q(c) for c in user_columns]
        cols_csv = ", ".join(q_user_columns)
        pg_alias_list = f" ({cols_csv})" if self.dialect == Dialect.POSTGRES and cols_csv else ""
        initial_populate_sql = f"INSERT INTO {mv_table} ({cols_csv})\n{raw_query};"

        ord_t3 = ", ".join(
            self._pg_offset_order_expr(c, col_types_by_pos[k - 1] if k - 1 < len(col_types_by_pos) else "", k)
            for k, c in enumerate(user_columns, start=1)
        )
        inc_spec = IncrementalBackfillSpec(
            mode="offset_batch",
            offset_insert_template=(
                f"INSERT INTO {mv_table} ({cols_csv})\n"
                f"SELECT {cols_csv} FROM (\n{raw_query}\n) AS __mv_init{pg_alias_list}\n"
                f"ORDER BY {ord_t3}\n"
                f"LIMIT ? OFFSET ?;"
            ),
        )

        refresh_query = self._mysql_apply_locking_read(raw_query)
        refresh_stmts = [
            f"DELETE FROM {mv_table};",
            f"INSERT INTO {mv_table} ({cols_csv})\n    {refresh_query};",
        ]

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
        for ref_idx, ref_table in enumerate(self.view.referenced_tables):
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
        )

