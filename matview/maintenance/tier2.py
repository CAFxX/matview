"""Tier 2: Group-scoped delta recomputation rules."""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from ..bound_sql import Slot, bound_sql
from .._host import MixinHost
from ..dialects.pg_statement import PG_GROUP_LOCK_BUCKETS, PgStatementBracket
from ..engines import (
    Dialect,
    EngineSubdialect,
    UnsupportedMaterializedViewError,
    _SQL_RESERVED_KEYWORDS,
    _sqlglot_dialect,
)
from ..logical_ir import (
    ColumnDef,
    IncrementalBackfillSpec,
    MaterializedViewPlan,
    SelectItem,
    TableSchema,
)
from ..sql_frontend import (
    _identifier_needs_quotes,
    pg_type_ref,
    _find_top_level_token,
    _has_subquery_ast,
    _sqlite_type_affinity,
    _split_top_level,
    _unquote_ident,
    parse_sql_ast,
)


class Tier2Mixin(MixinHost):
    def _can_push_down_group_filter_into_where(self) -> bool:
        # _inject_where_into_source_query uses top-level token scanning so
        # pushing group-key predicates into an outer WHERE that contains
        # subqueries (e.g. EXISTS / IN semi-joins) is safe and lets engines use
        # the outer table's group-key index before evaluating the subquery.
        return not self.view.has_compound_set_op

    def _inject_where_into_source_query(self, source_query_sql: str, extra_predicate: str) -> str:
        s = source_query_sql.strip().rstrip(";")
        tok_where = _find_top_level_token(s, (SQLGlotTokenType.WHERE,), dialect=self.dialect)
        tok_tail = _find_top_level_token(
            s,
            (
                SQLGlotTokenType.GROUP_BY,
                SQLGlotTokenType.HAVING,
                SQLGlotTokenType.WINDOW,
                SQLGlotTokenType.ORDER_BY,
                SQLGlotTokenType.LIMIT,
                SQLGlotTokenType.OFFSET,
                SQLGlotTokenType.FETCH,
                SQLGlotTokenType.FOR,
                SQLGlotTokenType.LOCK,
                SQLGlotTokenType.INTO,
            ),
            dialect=self.dialect,
        )
        if tok_where is not None:
            insert_pos = tok_where.end + 1
            before = s[: tok_where.start].rstrip()
            if tok_tail is not None:
                existing_w = s[insert_pos : tok_tail.start].strip()
                after = s[tok_tail.start :]
                return f"{before}\nWHERE ({extra_predicate}) AND ({existing_w})\n{after}"
            existing_w = s[insert_pos:].strip()
            return f"{before}\nWHERE ({extra_predicate}) AND ({existing_w})"
        if tok_tail is not None:
            before = s[: tok_tail.start].rstrip()
            after = s[tok_tail.start :]
            return f"{before}\nWHERE ({extra_predicate})\n{after}"
        return f"{s}\nWHERE ({extra_predicate})"

    def _tier2_subquery_tables(self) -> Set[str]:
        """Return lowercased table names referenced inside any subquery in
        WHERE, HAVING, SELECT expressions, or JOIN ON conditions."""
        clauses: List[str] = []
        if self.view.where_clause:
            clauses.append(self.view.where_clause)
        if self.view.having_clause:
            clauses.append(self.view.having_clause)
        for it in self.view.select_items:
            if it.raw_expr:
                clauses.append(it.raw_expr)
        for j in self.view.joins:
            if j.on_condition:
                clauses.append(j.on_condition)
        all_tables = {j.table_name.lower() for j in self.view.joins} | {self.view.base_table.lower()}
        subq_tables: Set[str] = set()
        for clause in clauses:
            try:
                ast = parse_sql_ast(clause, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return all_tables
            for subq in ast.find_all(sqlglot_exp.Select, sqlglot_exp.Subquery):
                for tbl in subq.find_all(sqlglot_exp.Table):
                    if tbl.name:
                        subq_tables.add(tbl.name.lower())
        return subq_tables

    def _tier2_semijoin_key_cols_for_table(
        self,
        base_t: str,
        group_mv_cols: List[Tuple[str, str]],
    ) -> Optional[List[Tuple[str, ...]]]:
        """For a single-outer-table Tier 2 view whose ``WHERE`` references
        subquery table ``base_t`` (distinct from the outer table), return the
        list of column-name tuples on ``base_t`` that map 1:1 to
        ``group_mv_cols``, or ``None`` if writes to ``base_t`` cannot be scoped
        from the changed row alone.

        Supported exact forms (every occurrence of ``base_t`` must match):
        - ``[NOT] EXISTS (SELECT ... FROM base_t WHERE <conjuncts equating each
          outer group key to a base_t column>)``
        - ``outer.k IN (SELECT base_t.col FROM base_t ...)`` in positive
          ``AND``/``OR`` context
        - ``outer.k NOT IN (SELECT base_t.col FROM base_t ...)`` (or any
          negated/3VL-sensitive ``IN``) only when BOTH ``outer.k`` and
          ``base_t.col`` are declared ``NOT NULL`` (so neither NULL values nor
          an empty ``base_t`` can flip unrelated groups).
        """
        if not group_mv_cols or len(self.view.joins) > 1 or not self.view.where_clause:
            return None
        base_low = base_t.lower()
        outer_low = self.view.base_table.lower()
        if base_low == outer_low:
            return None
        outer_ts = self._schemas_lower.get(outer_low)
        sub_ts = self._schemas_lower.get(base_low)
        if outer_ts is None or sub_ts is None:
            return None

        outer_aliases: Set[str] = {outer_low}
        if self.view.joins and self.view.joins[0].alias:
            outer_aliases.add(self.view.joins[0].alias.lower())

        outer_cols_by_low: Dict[str, ColumnDef] = {c.lower(): cd for c, cd in outer_ts.columns.items()}
        sub_cols_by_low: Dict[str, ColumnDef] = {c.lower(): cd for c, cd in sub_ts.columns.items()}

        def _unwrap_parens(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            while isinstance(node, sqlglot_exp.Paren):
                node = node.this
            return node

        # Every group key must be a plain column of the outer table.
        outer_group_cols: List[Tuple[str, ColumnDef]] = []
        for g_expr, _mv_col in group_mv_cols:
            try:
                g_ast = _unwrap_parens(parse_sql_ast(g_expr, dialect=self.dialect))
            except sqlglot.errors.SqlglotError:
                return None
            if not isinstance(g_ast, sqlglot_exp.Column):
                return None
            if g_ast.table and g_ast.table.lower() not in outer_aliases:
                return None
            c_low = g_ast.name.lower()
            c_def = outer_cols_by_low.get(c_low)
            if c_def is None:
                return None
            outer_group_cols.append((c_low, c_def))

        # base_t must not appear in HAVING, SELECT expressions, or JOIN ON.
        non_where_clauses: List[str] = []
        if self.view.having_clause:
            non_where_clauses.append(self.view.having_clause)
        for it in self.view.select_items:
            if it.raw_expr:
                non_where_clauses.append(it.raw_expr)
        for j in self.view.joins:
            if j.on_condition:
                non_where_clauses.append(j.on_condition)
        for clause in non_where_clauses:
            try:
                c_ast = parse_sql_ast(clause, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return None
            for tbl in c_ast.find_all(sqlglot_exp.Table):
                if tbl.name and tbl.name.lower() == base_low:
                    return None

        try:
            where_ast = parse_sql_ast(self.view.where_clause, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None

        matching_tables = [
            tbl for tbl in where_ast.find_all(sqlglot_exp.Table)
            if tbl.name and tbl.name.lower() == base_low
        ]
        if not matching_tables:
            return None

        def _is_sub_col(node: sqlglot_exp.Expr, sub_aliases: Set[str]) -> Optional[Tuple[str, ColumnDef]]:
            n = _unwrap_parens(node)
            if not isinstance(n, sqlglot_exp.Column):
                return None
            c_low = n.name.lower()
            c_def = sub_cols_by_low.get(c_low)
            if c_def is None:
                return None
            if n.table:
                return (c_def.name, c_def) if n.table.lower() in sub_aliases else None
            # Unqualified column inside subquery resolves to inner table first.
            return (c_def.name, c_def)

        def _is_outer_col(node: sqlglot_exp.Expr, sub_aliases: Set[str]) -> Optional[str]:
            n = _unwrap_parens(node)
            if not isinstance(n, sqlglot_exp.Column):
                return None
            c_low = n.name.lower()
            if c_low not in outer_cols_by_low:
                return None
            if n.table:
                t_low = n.table.lower()
                if t_low in outer_aliases and t_low not in sub_aliases:
                    return c_low
                return None
            # Unqualified column resolves to outer table only if not in inner table.
            return None if c_low in sub_cols_by_low else c_low

        def _collations_match(a_def: ColumnDef, b_def: ColumnDef) -> bool:
            return (a_def.collation or "").lower() == (b_def.collation or "").lower()

        def _types_match(a_def: ColumnDef, b_def: ColumnDef) -> bool:
            a_ty = (a_def.data_type or "").strip().upper()
            b_ty = (b_def.data_type or "").strip().upper()
            return bool(a_ty) and a_ty == b_ty

        def _flatten_and_conjuncts(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
            n = _unwrap_parens(node)
            if isinstance(n, sqlglot_exp.And):
                return _flatten_and_conjuncts(n.this) + _flatten_and_conjuncts(n.expression)
            return [n]

        def _has_enclosing_query(node: sqlglot_exp.Expr) -> bool:
            cur = node.parent
            while cur is not None:
                if isinstance(cur, (sqlglot_exp.Select, sqlglot_exp.Subquery)):
                    return True
                cur = cur.parent
            return False

        key_tuples: List[Tuple[str, ...]] = []
        seen_tuples: Set[Tuple[str, ...]] = set()

        for tbl in matching_tables:
            # Must be the sole FROM table of its immediate enclosing SELECT.
            from_node = tbl.parent
            if not isinstance(from_node, sqlglot_exp.From):
                return None
            sub_select = from_node.parent
            if not isinstance(sub_select, sqlglot_exp.Select):
                return None
            if (
                sub_select.args.get("joins")
                or sub_select.args.get("with_")
                or sub_select.args.get("limit")
                or sub_select.args.get("offset")
                or sub_select.args.get("group")
                or sub_select.args.get("having")
                or sub_select.args.get("windows")
                or sub_select.args.get("qualify")
                or isinstance(sub_select.parent, sqlglot_exp.Union)
            ):
                return None
            # No aggregates, window functions, or nested subqueries inside sub_select.
            if any(sub_select.find_all(sqlglot_exp.AggFunc, sqlglot_exp.Window)):
                return None
            for nested in sub_select.find_all(sqlglot_exp.Select, sqlglot_exp.Subquery):
                if nested is not sub_select:
                    return None

            alias_node = tbl.args.get("alias")
            if isinstance(alias_node, sqlglot_exp.TableAlias) and alias_node.columns:
                # Positional column-alias list (e.g. ``FROM b AS q(k, x)``) renames
                # b's columns by position, so q.k is not necessarily b.k.
                return None
            sub_aliases: Set[str] = {base_low}
            if tbl.alias:
                sub_aliases.add(tbl.alias.lower())

            # Unwrap optional Subquery wrapper around sub_select.
            wrapper: sqlglot_exp.Expr = sub_select
            if isinstance(wrapper.parent, sqlglot_exp.Subquery):
                wrapper = wrapper.parent
            parent = wrapper.parent

            if isinstance(parent, sqlglot_exp.Exists):
                if _has_enclosing_query(parent):
                    return None
                where_node = sub_select.args.get("where")
                if where_node is None or where_node.this is None:
                    return None
                eq_map: Dict[str, Tuple[str, ColumnDef]] = {}
                for conj in _flatten_and_conjuncts(where_node.this):
                    if not isinstance(conj, (sqlglot_exp.EQ, sqlglot_exp.NullSafeEQ)):
                        continue
                    lhs_s = _is_sub_col(conj.this, sub_aliases)
                    rhs_o = _is_outer_col(conj.expression, sub_aliases)
                    if lhs_s is not None and rhs_o is not None:
                        eq_map.setdefault(rhs_o, lhs_s)
                        continue
                    rhs_s = _is_sub_col(conj.expression, sub_aliases)
                    lhs_o = _is_outer_col(conj.this, sub_aliases)
                    if rhs_s is not None and lhs_o is not None:
                        eq_map.setdefault(lhs_o, rhs_s)
                matched: List[str] = []
                for o_low, o_def in outer_group_cols:
                    got = eq_map.get(o_low)
                    if got is None:
                        return None
                    b_col_name, b_col_def = got
                    if not _collations_match(o_def, b_col_def) or not _types_match(o_def, b_col_def):
                        return None
                    matched.append(b_col_name)
                tup = tuple(matched)
            elif isinstance(parent, sqlglot_exp.In) and parent.args.get("query") is wrapper:
                if _has_enclosing_query(parent) or len(outer_group_cols) != 1:
                    return None
                o_low, o_def = outer_group_cols[0]
                in_lhs = _unwrap_parens(parent.this)
                if not isinstance(in_lhs, sqlglot_exp.Column):
                    return None
                if in_lhs.table and in_lhs.table.lower() not in outer_aliases:
                    return None
                if in_lhs.name.lower() != o_low:
                    return None
                if len(sub_select.expressions) != 1:
                    return None
                proj = sub_select.expressions[0]
                if isinstance(proj, sqlglot_exp.Alias):
                    proj = proj.this
                got_b = _is_sub_col(proj, sub_aliases)
                if got_b is None:
                    return None
                b_col_name, b_col_def = got_b
                if not _collations_match(o_def, b_col_def) or not _types_match(o_def, b_col_def):
                    return None
                # Positive IN inside top-level AND/OR is immune to NULLs in b_col
                # or empty b. Negated or 3VL-sensitive IN (NOT IN, CASE, IS, ...)
                # requires BOTH outer.k and b.col to be NOT NULL.
                is_pure_positive = True
                anc = parent.parent
                while anc is not None:
                    if not isinstance(anc, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren)):
                        is_pure_positive = False
                        break
                    anc = anc.parent
                if not is_pure_positive and not (o_def.not_null and b_col_def.not_null):
                    return None
                tup = (b_col_name,)
            else:
                return None

            if tup not in seen_tuples:
                seen_tuples.add(tup)
                key_tuples.append(tup)

        return key_tuples or None

    def _tier2_ident_expr(
        self,
        name: str,
        original_ident: Optional[sqlglot_exp.Identifier] = None,
    ) -> sqlglot_exp.Identifier:
        if isinstance(original_ident, sqlglot_exp.Identifier) and original_ident.quoted:
            return sqlglot_exp.to_identifier(original_ident.name, quoted=True)
        return sqlglot_exp.to_identifier(name, quoted=_identifier_needs_quotes(name, self.dialect))

    def _tier2_raw_join_metadata(
        self,
    ) -> Tuple[List[str], List[sqlglot_exp.Identifier]]:
        """Extract raw table SQL (preserving schema qualification and quoting)
        and exact outer alias Identifiers for each join from ``raw_select_sql``."""
        sg_d = _sqlglot_dialect(self.dialect)
        fallback_tables = [self._q_source(j.table_name) for j in self.view.joins]
        fallback_aliases = [self._tier2_ident_expr(j.alias) for j in self.view.joins]
        try:
            q_ast = parse_sql_ast(self.view.raw_select_sql.strip().rstrip(";"), dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return fallback_tables, fallback_aliases
        if not isinstance(q_ast, sqlglot_exp.Select):
            return fallback_tables, fallback_aliases
        from_node = q_ast.args.get("from_") or q_ast.args.get("from")
        if from_node is None or not isinstance(from_node.this, sqlglot_exp.Table):
            return fallback_tables, fallback_aliases
        tbl_nodes: List[sqlglot_exp.Table] = [from_node.this]
        for j_node in q_ast.args.get("joins") or ():
            if isinstance(j_node.this, sqlglot_exp.Table):
                tbl_nodes.append(j_node.this)
            else:
                return fallback_tables, fallback_aliases
        if len(tbl_nodes) != len(self.view.joins):
            return fallback_tables, fallback_aliases
        raw_tables: List[str] = []
        outer_aliases: List[sqlglot_exp.Identifier] = []
        for idx, tbl_node in enumerate(tbl_nodes):
            bare_tbl = tbl_node.copy()
            bare_tbl.set("alias", None)
            raw_tables.append(bare_tbl.sql(dialect=sg_d))
            alias_arg = tbl_node.args.get("alias")
            if isinstance(alias_arg, sqlglot_exp.TableAlias) and isinstance(alias_arg.this, sqlglot_exp.Identifier):
                outer_aliases.append(alias_arg.this.copy())
            elif isinstance(tbl_node.this, sqlglot_exp.Identifier):
                outer_aliases.append(tbl_node.this.copy())
            else:
                outer_aliases.append(fallback_aliases[idx])
        return raw_tables, outer_aliases

    def _tier2_typed_null_node(
        self,
        col_def: Optional[ColumnDef],
        *,
        allow_untyped_null: bool = True,
    ) -> Optional[sqlglot_exp.Expr]:
        if self.dialect != Dialect.POSTGRES or col_def is None:
            return sqlglot_exp.Null()
        dt = self._normalize_dialect_type(col_def.data_type).strip()
        m_coll = re.search(
            r"(\s+COLLATE\s+(?:(?:\"[^\"]+\"|\S+)\.)?(?:\"[^\"]+\"|\S+))\s*$",
            dt,
            re.IGNORECASE,
        )
        if m_coll:
            base_dt = dt[: m_coll.start()].strip()
            coll_tail = m_coll.group(1)
        else:
            base_dt = dt
            coll_tail = ""
        if not base_dt or base_dt.upper() in ("ARRAY", "USER-DEFINED"):
            return sqlglot_exp.Null() if allow_untyped_null else None
        try:
            return parse_sql_ast(f"CAST(NULL AS {base_dt}){coll_tail}", dialect=Dialect.POSTGRES)
        except sqlglot.errors.SqlglotError:
            return sqlglot_exp.Null() if allow_untyped_null else None

    def _tier2_join_graph_info(
        self,
    ) -> Tuple[
        Dict[str, int],
        Dict[str, int],
        List[Optional[TableSchema]],
        Set[int],
        bool,
        bool,
    ]:
        """Build join-graph lookup maps and outer-join nullability metadata."""
        tbl_counts: Dict[str, int] = {}
        for j in self.view.joins:
            t_low = j.table_name.lower()
            tbl_counts[t_low] = tbl_counts.get(t_low, 0) + 1

        join_quals: Dict[str, int] = {}
        schemas_by_idx: List[Optional[TableSchema]] = []
        col_owners: Dict[str, List[int]] = {}
        nullable_join_indices: Set[int] = set()
        has_fk_cascade = False
        has_natural_join = False

        for idx, j in enumerate(self.view.joins):
            join_quals[j.alias.lower()] = idx
            if tbl_counts.get(j.table_name.lower(), 0) == 1:
                join_quals.setdefault(j.table_name.lower(), idx)
            ts_j = self._schemas_lower.get(j.table_name.lower())
            schemas_by_idx.append(ts_j)
            if ts_j:
                if ts_j.fk_cascade_actions:
                    has_fk_cascade = True
                for c_name in ts_j.columns:
                    col_owners.setdefault(c_name.lower(), []).append(idx)
            jt_up = j.join_type.upper()
            if "NATURAL" in jt_up:
                has_natural_join = True
            if "LEFT" in jt_up:
                nullable_join_indices.add(idx)
            elif "RIGHT" in jt_up:
                nullable_join_indices.update(range(idx))
            elif "FULL" in jt_up:
                nullable_join_indices.update(range(idx + 1))

        unqual_col_to_join = {
            c_low: idxs[0] for c_low, idxs in col_owners.items() if len(idxs) == 1
        }
        return (
            join_quals,
            unqual_col_to_join,
            schemas_by_idx,
            nullable_join_indices,
            has_fk_cascade,
            has_natural_join,
        )

    def _tier2_resolve_col(
        self,
        col: sqlglot_exp.Column,
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
    ) -> Optional[Tuple[int, ColumnDef]]:
        col_low = col.name.lower()
        if not col_low:
            return None
        if col.table:
            j_idx = join_quals.get(col.table.lower())
            if j_idx is None:
                return None
        else:
            j_idx = unqual_col_to_join.get(col_low)
            if j_idx is None:
                return None
        ts_j = schemas_by_idx[j_idx]
        if ts_j is None:
            return None
        for c_def in ts_j.columns.values():
            if c_def.name.lower() == col_low:
                return j_idx, c_def
        return None

    def _tier2_on_strict_null_rejecting(
        self,
        on_sql: str,
        nullified: Set[int],
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
    ) -> Tuple[Optional[Set[int]], bool]:
        """Return ``(referenced_join_indices, is_strict_null_rejecting)`` for an ON clause."""
        try:
            ast = parse_sql_ast(on_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None, False
        if ast.find(sqlglot_exp.Select) is not None or ast.find(sqlglot_exp.Subquery) is not None:
            return None, False

        refs: Set[int] = set()
        for col in ast.find_all(sqlglot_exp.Column):
            resolved = self._tier2_resolve_col(col, join_quals, unqual_col_to_join, schemas_by_idx)
            if resolved is None:
                return None, False
            refs.add(resolved[0])

        def _strict_null_prop(node: Optional[sqlglot_exp.Expr]) -> bool:
            if node is None:
                return False
            if isinstance(node, sqlglot_exp.Column):
                res = self._tier2_resolve_col(node, join_quals, unqual_col_to_join, schemas_by_idx)
                return res is not None and res[0] in nullified
            if isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Neg, sqlglot_exp.Cast)):
                return _strict_null_prop(node.this)
            if isinstance(
                node,
                (
                    sqlglot_exp.Add,
                    sqlglot_exp.Sub,
                    sqlglot_exp.Mul,
                    sqlglot_exp.Div,
                    sqlglot_exp.Mod,
                ),
            ):
                return _strict_null_prop(node.this) or _strict_null_prop(node.expression)
            return False

        conjuncts: List[sqlglot_exp.Expr] = []
        stack: List[sqlglot_exp.Expr] = [ast]
        while stack:
            cur = stack.pop()
            if isinstance(cur, sqlglot_exp.Paren) and cur.this is not None:
                stack.append(cur.this)
            elif isinstance(cur, sqlglot_exp.And):
                if cur.this is not None:
                    stack.append(cur.this)
                if cur.expression is not None:
                    stack.append(cur.expression)
            else:
                conjuncts.append(cur)

        strict_cmp_types = (
            sqlglot_exp.EQ,
            sqlglot_exp.NEQ,
            sqlglot_exp.LT,
            sqlglot_exp.LTE,
            sqlglot_exp.GT,
            sqlglot_exp.GTE,
        )
        is_strict = any(
            isinstance(c, strict_cmp_types)
            and (_strict_null_prop(c.this) or _strict_null_prop(c.expression))
            for c in conjuncts
        )
        return refs, is_strict

    def _tier2_nullified_join_indices(
        self,
        target_idx: int,
        nullable_join_indices: Set[int],
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
    ) -> Optional[Set[int]]:
        """Compute the exact set of join indices that become NULL-extended when
        ``self.view.joins[target_idx]`` stops matching, or ``None`` if scoping
        must fail closed to a full view refresh."""
        # Fail closed on 3+-table FULL OUTER JOINs (two-sided nullification).
        if len(self.view.joins) > 2 and any("FULL" in j.join_type.upper() for j in self.view.joins):
            return None
        own_on = self.view.joins[target_idx].on_condition
        if own_on:
            try:
                own_ast = parse_sql_ast(own_on, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return None
            if own_ast.find(sqlglot_exp.Select) is not None or own_ast.find(sqlglot_exp.Subquery) is not None:
                return None
        if target_idx not in nullable_join_indices:
            return set()
        target_jt = self.view.joins[target_idx].join_type.upper()
        # A LEFT or FULL join at target_idx is immediately nullified at target_idx;
        # a FROM/INNER/CROSS/RIGHT join is only nullified once a subsequent RIGHT or
        # FULL join null-extends its left subtree (0..k-1).
        immediately_nullified = "LEFT" in target_jt or "FULL" in target_jt
        nullified: Set[int] = {target_idx} if immediately_nullified else set()
        eliminates_left_subtree = "LEFT" not in target_jt
        for k in range(target_idx + 1, len(self.view.joins)):
            j_k = self.view.joins[k]
            jt_k = j_k.join_type.upper()
            on_refs: Optional[Set[int]] = set()
            is_strict = False
            if j_k.on_condition:
                check_nulls = nullified | ({target_idx} if "FULL" in jt_k and len(self.view.joins) == 2 else set())
                on_refs, is_strict = self._tier2_on_strict_null_rejecting(
                    j_k.on_condition, check_nulls, join_quals, unqual_col_to_join, schemas_by_idx
                )
                if on_refs is None:
                    return None
            touches_nullified = bool(on_refs & nullified)
            if "FULL" in jt_k:
                # 2-table `o FULL OUTER JOIN p`: modifying o nullifies only o.
                if len(self.view.joins) == 2 and target_idx == 0 and k == 1 and is_strict:
                    nullified.add(0)
                    continue
                return None
            if "RIGHT" in jt_k:
                if touches_nullified and not is_strict:
                    return None
                if touches_nullified or eliminates_left_subtree:
                    nullified.update(range(k))
                eliminates_left_subtree = False
                continue
            if not touches_nullified:
                continue
            if not is_strict:
                return None
            if "LEFT" in jt_k:
                nullified.add(k)
            else:
                # INNER JOIN depending on a nullified table can change match set.
                return None
        return nullified

    def _tier2_ast_qualify_outer(
        self,
        expr: str,
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
        outer_aliases: Sequence[sqlglot_exp.Identifier],
    ) -> Optional[str]:
        """Qualify all column references in ``expr`` against the outer join aliases."""
        sg_d = _sqlglot_dialect(self.dialect)
        try:
            ast = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        failed = False

        def _tx(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            nonlocal failed
            if isinstance(node, sqlglot_exp.Column):
                resolved = self._tier2_resolve_col(node, join_quals, unqual_col_to_join, schemas_by_idx)
                if resolved is None:
                    failed = True
                    return node
                j_idx, c_def = resolved
                orig_col = node.this if isinstance(node.this, sqlglot_exp.Identifier) else None
                return sqlglot_exp.Column(
                    this=self._tier2_ident_expr(c_def.name, orig_col),
                    table=outer_aliases[j_idx].copy(),
                )
            return node

        out_ast = ast.transform(_tx)
        if failed:
            return None
        return out_ast.sql(dialect=sg_d)

    def _tier2_ast_rewrite_single_join(
        self,
        expr: str,
        target_idx: int,
        rec_prefix: str,
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
    ) -> Optional[str]:
        """Rewrite ``expr`` against ``rec_prefix`` if every column reference
        resolves to ``self.view.joins[target_idx]``."""
        sg_d = _sqlglot_dialect(self.dialect)
        try:
            ast = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        saw_col = False
        failed = False

        def _tx(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            nonlocal saw_col, failed
            if isinstance(node, sqlglot_exp.Column):
                resolved = self._tier2_resolve_col(node, join_quals, unqual_col_to_join, schemas_by_idx)
                if resolved is None or resolved[0] != target_idx:
                    failed = True
                    return node
                saw_col = True
                _, c_def = resolved
                orig_col = node.this if isinstance(node.this, sqlglot_exp.Identifier) else None
                return sqlglot_exp.Column(
                    this=self._tier2_ident_expr(c_def.name, orig_col),
                    table=sqlglot_exp.to_identifier(rec_prefix, quoted=False),
                )
            return node

        out_ast = ast.transform(_tx)
        if failed or not saw_col:
            return None
        return out_ast.sql(dialect=sg_d)

    def _tier2_ast_remap_and_nullify(
        self,
        expr: str,
        alias_by_idx: Optional[Dict[int, str]],
        nullified_indices: Set[int],
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
    ) -> Optional[str]:
        """AST-remap column references to ``alias_by_idx`` and replace columns
        from ``nullified_indices`` with (typed) NULL."""
        sg_d = _sqlglot_dialect(self.dialect)
        try:
            ast = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        is_bare_col = isinstance(ast, sqlglot_exp.Column)
        failed = False

        def _tx(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            nonlocal failed
            if isinstance(node, sqlglot_exp.Column):
                resolved = self._tier2_resolve_col(node, join_quals, unqual_col_to_join, schemas_by_idx)
                if resolved is None:
                    failed = True
                    return node
                j_idx, c_def = resolved
                if j_idx in nullified_indices:
                    tn = self._tier2_typed_null_node(c_def, allow_untyped_null=is_bare_col)
                    if tn is None:
                        failed = True
                        return node
                    return tn
                if alias_by_idx is not None:
                    orig_col = node.this if isinstance(node.this, sqlglot_exp.Identifier) else None
                    return sqlglot_exp.Column(
                        this=self._tier2_ident_expr(c_def.name, orig_col),
                        table=sqlglot_exp.to_identifier(alias_by_idx[j_idx], quoted=False),
                    )
            return node

        out_ast = ast.transform(_tx)
        if failed:
            return None
        return out_ast.sql(dialect=sg_d)

    def _tier2_build_inner_from_sql(
        self,
        target_idx: int,
        inline_row_table: str,
        alias_by_idx: Dict[int, str],
        raw_tables: Sequence[str],
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
        also_inline: Optional[Dict[int, str]] = None,
    ) -> Optional[str]:
        """Build the join graph with ``self.view.joins[target_idx]`` replaced by
        ``inline_row_table`` and all ON clauses remapped to ``alias_by_idx``;
        ``also_inline`` replaces further occurrences (of the same table) too."""
        is_two_table_full = (
            len(self.view.joins) == 2
            and "FULL" in self.view.joins[1].join_type.upper()
        )
        join_parts: List[str] = []
        for idx, j in enumerate(self.view.joins):
            remapped_alias = alias_by_idx[idx]
            tbl_expr = (
                inline_row_table
                if idx == target_idx
                else (also_inline or {}).get(idx, f"{raw_tables[idx]} AS {remapped_alias}")
            )
            if idx == 0:
                join_parts.append(tbl_expr)
            else:
                on_sql = ""
                if j.on_condition:
                    remapped_on = self._tier2_ast_remap_and_nullify(
                        j.on_condition,
                        alias_by_idx,
                        set(),
                        join_quals,
                        unqual_col_to_join,
                        schemas_by_idx,
                    )
                    if remapped_on is None:
                        return None
                    on_sql = f" ON {remapped_on}"
                jt_up = j.join_type.upper()
                if is_two_table_full and idx == 1:
                    eff_join_type = "LEFT JOIN" if target_idx == 0 else "RIGHT JOIN"
                elif idx == target_idx and j.on_condition and "RIGHT" not in jt_up and "FULL" not in jt_up:
                    eff_join_type = "INNER JOIN"
                elif idx > target_idx and j.on_condition and "RIGHT" in jt_up:
                    # A change to the left of a RIGHT JOIN affects only the right-side
                    # rows that the changed row matches; keeping the unmatched ones
                    # would scope every group.
                    eff_join_type = "INNER JOIN"
                else:
                    eff_join_type = j.join_type
                join_parts.append(f"{eff_join_type} {tbl_expr}{on_sql}")
        return " ".join(join_parts)

    def _group_scope_predicate_for_table(
        self,
        base_t: str,
        group_mv_cols: List[Tuple[str, str]],
        lhs_table_alias: Optional[str],
        record_prefix: str,
    ) -> Optional[str]:
        if not group_mv_cols:
            return None

        if len(self.view.joins) <= 1 and base_t.lower() != self.view.base_table.lower():
            semijoin_key_tuples = self._tier2_semijoin_key_cols_for_table(base_t, group_mv_cols)
            if semijoin_key_tuples is None:
                return None

            def _sj_lhs_expr(g_expr: str, mv_col: str) -> str:
                if lhs_table_alias:
                    return f"{lhs_table_alias}.{self._q(mv_col)}"
                if record_prefix in ("__mv_new_rows", "__mv_old_rows") and self.view.joins:
                    outer_alias = self._q(self.view.joins[0].alias or self.view.base_table)
                    return f"({self._rewrite_expr_for_record(g_expr, outer_alias)})"
                return f"({g_expr})"

            branch_preds: List[str] = []
            for key_tuple in semijoin_key_tuples:
                conds: List[str] = []
                for (g_expr, mv_col), b_col in zip(group_mv_cols, key_tuple):
                    rhs_e = f"{record_prefix}.{self._q(b_col)}"
                    conds.append(
                        self._null_safe_eq(_sj_lhs_expr(g_expr, mv_col), f"({rhs_e})", is_nullable=True)
                    )
                branch_preds.append(" AND ".join(conds))
            pred_str = branch_preds[0] if len(branch_preds) == 1 else " OR ".join(f"({p})" for p in branch_preds)
            if record_prefix in ("__mv_new_rows", "__mv_old_rows"):
                return f"EXISTS (SELECT 1 FROM {record_prefix} WHERE {pred_str})"
            return pred_str
        if base_t.lower() in self._tier2_subquery_tables():
            return None

        if len(self.view.joins) == 1:
            def _single_lhs_expr(g_expr: str, mv_col: str) -> str:
                if lhs_table_alias:
                    return f"{lhs_table_alias}.{self._q(mv_col)}"
                if record_prefix in ("__mv_new_rows", "__mv_old_rows") and self.view.joins:
                    outer_alias = self._q(self.view.joins[0].alias or base_t)
                    return f"({self._rewrite_expr_for_record(g_expr, outer_alias)})"
                return f"({g_expr})"

            conds: List[str] = []
            for g_expr, mv_col in group_mv_cols:
                rhs_e = self._rewrite_expr_for_record(g_expr, record_prefix)
                conds.append(self._null_safe_eq(_single_lhs_expr(g_expr, mv_col), f"({rhs_e})", is_nullable=True))
            cond_str = " AND ".join(conds)
            if record_prefix in ("__mv_new_rows", "__mv_old_rows"):
                return f"EXISTS (SELECT 1 FROM {record_prefix} WHERE {cond_str})"
            return cond_str

        matching_joins = [
            (idx, j)
            for idx, j in enumerate(self.view.joins)
            if j.table_name.lower() == base_t.lower()
        ]
        if not matching_joins:
            return None

        (
            join_quals,
            unqual_col_to_join,
            schemas_by_idx,
            nullable_join_indices,
            has_fk_cascade,
            has_natural_join,
        ) = self._tier2_join_graph_info()
        if has_natural_join:
            return None

        raw_tables, outer_aliases = self._tier2_raw_join_metadata()

        lhs_exprs: List[str] = []
        for g_expr, mv_col in group_mv_cols:
            if lhs_table_alias:
                lhs_exprs.append(f"{lhs_table_alias}.{self._q(mv_col)}")
            else:
                qual_g = self._tier2_ast_qualify_outer(
                    g_expr, join_quals, unqual_col_to_join, schemas_by_idx, outer_aliases
                )
                if qual_g is None:
                    return None
                lhs_exprs.append(f"({qual_g})")

        ts_target = self._schemas_lower[base_t.lower()]
        alias_by_idx = {idx: f"__mv_j_{idx}" for idx in range(len(self.view.joins))}

        occurrence_preds: List[str] = []
        self_join_non_owners: List[int] = []
        for target_idx, _target_join in matching_joins:
            nullified_indices = self._tier2_nullified_join_indices(
                target_idx, nullable_join_indices, join_quals, unqual_col_to_join, schemas_by_idx
            )
            if nullified_indices is None:
                return None

            # If this join occurrence owns all group expressions directly, compare
            # directly against OLD/NEW (plus the NULL-extended group key when
            # this join is on the nullable side of an outer join).
            direct_conds: List[str] = []
            all_owned = True
            for (g_expr, _mv_col), lhs_e in zip(group_mv_cols, lhs_exprs):
                rewritten = self._tier2_ast_rewrite_single_join(
                    g_expr, target_idx, record_prefix, join_quals, unqual_col_to_join, schemas_by_idx
                )
                if rewritten is None:
                    all_owned = False
                    break
                direct_conds.append(self._null_safe_eq(lhs_e, f"({rewritten})", is_nullable=True))

            if all_owned and direct_conds:
                cond_str = " AND ".join(direct_conds)
                if record_prefix in ("__mv_new_rows", "__mv_old_rows"):
                    matched_pred = f"EXISTS (SELECT 1 FROM {record_prefix} WHERE {cond_str})"
                else:
                    matched_pred = cond_str
                if nullified_indices:
                    unmatched_conds: List[str] = []
                    for (g_expr, _mv_col), lhs_e in zip(group_mv_cols, lhs_exprs):
                        unmatched_e = self._tier2_ast_remap_and_nullify(
                            g_expr, None, nullified_indices, join_quals, unqual_col_to_join, schemas_by_idx
                        )
                        if unmatched_e is None:
                            return None
                        unmatched_conds.append(
                            self._null_safe_eq(lhs_e, f"({unmatched_e})", is_nullable=True)
                        )
                    unmatched_pred = " AND ".join(unmatched_conds)
                    if record_prefix in ("__mv_new_rows", "__mv_old_rows"):
                        unmatched_pred = f"(EXISTS (SELECT 1 FROM {record_prefix}) AND {unmatched_pred})"
                    occurrence_preds.append(f"(({matched_pred}) OR ({unmatched_pred}))")
                else:
                    occurrence_preds.append(matched_pred)
                continue

            # When FK cascades can mutate joined tables before triggers see the
            # pre-cascade join pair, or when self-joins require correlating two
            # aliases against OLD/NEW simultaneously, fall back safely to full
            # refresh (all_owned keys do not join other tables and stay scoped).
            if has_fk_cascade:
                return None
            if len(matching_joins) > 1:
                # A self-join: scoped below, SQLite inner joins only.
                if self.dialect != Dialect.SQLITE or nullable_join_indices:
                    return None
                self_join_non_owners.append(target_idx)
                continue

            if lhs_table_alias is None and self.dialect == Dialect.MYSQL and self.subdialect == EngineSubdialect.MARIADB:
                # The EXISTS below would be correlated on raw base-table columns (`lhs_exprs`), which is only safe
                # to push into the source query where MariaDB's subquery cache is not keyed by them: it caches the
                # answer by the outer columns' values under their collation, so PAD-equal values ('a', 'a ') share
                # one answer even when the group key is a function of them (LENGTH(h)), and groups are dropped or
                # duplicated. The caller filters the source query's own group-key columns instead (`__mv_src`), whose
                # values are the keys the subquery compares.
                return None

            if record_prefix in ("__mv_new_rows", "__mv_old_rows"):
                inline_row_table = f"{record_prefix} AS {alias_by_idx[target_idx]}"
            else:
                inline_row_table = self._trigger_row_derived_table(ts_target, record_prefix, alias_by_idx[target_idx])

            from_join_sql = self._tier2_build_inner_from_sql(
                target_idx,
                inline_row_table,
                alias_by_idx,
                raw_tables,
                join_quals,
                unqual_col_to_join,
                schemas_by_idx,
            )
            if from_join_sql is None:
                return None

            match_conds: List[str] = []
            for (g_expr, _mv_col), lhs_e in zip(group_mv_cols, lhs_exprs):
                remapped_g = self._tier2_ast_remap_and_nullify(
                    g_expr, alias_by_idx, set(), join_quals, unqual_col_to_join, schemas_by_idx
                )
                if remapped_g is None:
                    return None
                eq_cond = self._null_safe_eq(lhs_e, f"({remapped_g})", is_nullable=True)
                if nullified_indices:
                    unmatched_g = self._tier2_ast_remap_and_nullify(
                        g_expr, alias_by_idx, nullified_indices, join_quals, unqual_col_to_join, schemas_by_idx
                    )
                    if unmatched_g is None:
                        return None
                    if unmatched_g != remapped_g:
                        unmatched_eq = self._null_safe_eq(lhs_e, f"({unmatched_g})", is_nullable=True)
                        match_conds.append(f"({eq_cond} OR {unmatched_eq})")
                    else:
                        match_conds.append(eq_cond)
                else:
                    match_conds.append(eq_cond)

            occurrence_preds.append(
                f"EXISTS (\n"
                f"        SELECT 1 FROM {from_join_sql}\n"
                f"        WHERE {' AND '.join(match_conds)}\n"
                f"    )"
            )

        if self_join_non_owners:
            self_join_pred = self._self_join_group_scope_predicate(
                ts_target,
                self_join_non_owners,
                group_mv_cols,
                lhs_exprs,
                record_prefix,
                alias_by_idx,
                (raw_tables, join_quals, unqual_col_to_join, schemas_by_idx),
            )
            if self_join_pred is None:
                return None
            occurrence_preds.append(self_join_pred)

        if len(occurrence_preds) == 1:
            return occurrence_preds[0]
        return "(" + " OR ".join(f"({p})" for p in occurrence_preds) + ")"

    def _self_join_group_scope_predicate(
        self,
        ts_target: TableSchema,
        non_owners: Sequence[int],
        group_mv_cols: List[Tuple[str, str]],
        lhs_exprs: Sequence[str],
        record_prefix: str,
        alias_by_idx: Dict[int, str],
        graph: Tuple[Sequence[str], Dict[str, int], Dict[str, int], List[Optional[TableSchema]]],
    ) -> Optional[str]:
        """Groups holding a joined row that contains the changed row in an
        occurrence of its table that does not own the group key (an inner
        self-join; the occurrences that own it are compared directly).

        ``NEW`` rows are read back from the table by the AFTER trigger, so one
        occurrence at a time is replaced by the record. ``OLD`` rows are gone
        from the table: a joined row of the old state may contain the old row in
        several occurrences at once, so every non-empty subset of the occurrences
        is replaced by the record (the others read the table, whose other rows
        are those of the old state). A superset of groups is harmless: they are
        recomputed from the current rows."""
        raw_tables, join_quals, unqual_col_to_join, schemas_by_idx = graph
        # Only a single group column has a key set the store's index can serve;
        # a correlated EXISTS per store row would cost more than the refresh.
        if len(group_mv_cols) != 1 or not self._tier2_on_collations_uniform(
            join_quals, unqual_col_to_join, schemas_by_idx
        ):
            return None
        # Positive allow-list, from the catalog: the key is one bare column under
        # the BINARY collation that is TEXT affinity or INTEGER in a STRICT table.
        # Such a column holds no two values that are equal yet distinguishable
        # (integer 2 and real 2.0, '1' and 1, -0.0 and 0.0, a NOCASE spelling; a
        # non-STRICT INTEGER column keeps the real -2^63 beside the integer), so the group shows
        # the same value whichever rows the recompute meets first; any other key
        # keeps the unscoped refresh, which is the live view's own evaluation.
        # The OLD key set has one arm per subset of occurrences, so it is bounded
        # (7 arms) rather than exponential.
        try:
            g_ast = parse_sql_ast(group_mv_cols[0][0], dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        if not isinstance(g_ast, sqlglot_exp.Column) or len(non_owners) > 3:
            return None
        resolved = self._tier2_resolve_col(g_ast, join_quals, unqual_col_to_join, schemas_by_idx)
        if resolved is None:
            return None
        key_col = resolved[1]
        key_table = schemas_by_idx[resolved[0]]
        affinity = _sqlite_type_affinity(key_col.data_type)
        single_spelling = affinity == "TEXT" or (affinity == "INTEGER" and key_table is not None and key_table.strict)
        if not single_spelling or (key_col.collation or "BINARY").upper() != "BINARY":
            return None
        subsets: List[Tuple[int, ...]] = [(idx,) for idx in non_owners]
        if record_prefix == "OLD":
            subsets = [
                tuple(idx for bit, idx in enumerate(non_owners) if mask >> bit & 1)
                for mask in range(1, 1 << len(non_owners))
            ]
        g_expr = group_mv_cols[0][0]
        remapped_g = self._tier2_ast_remap_and_nullify(
            g_expr, alias_by_idx, set(), join_quals, unqual_col_to_join, schemas_by_idx
        )
        if remapped_g is None:
            return None
        key_arms: List[str] = []
        null_arms: List[str] = []
        for subset in subsets:
            inline = {
                idx: self._trigger_row_derived_table(ts_target, record_prefix, alias_by_idx[idx]) for idx in subset
            }
            from_join_sql = self._tier2_build_inner_from_sql(
                subset[0],
                inline[subset[0]],
                alias_by_idx,
                raw_tables,
                join_quals,
                unqual_col_to_join,
                schemas_by_idx,
                also_inline=inline,
            )
            if from_join_sql is None:
                return None
            # COALESCE(.., NULL) strips the source column's affinity so the
            # store's key index serves `key IN (SELECT ...)` (see
            # `_tier2_sargable_single_key_preds`).
            key_arms.append(
                f"SELECT COALESCE(({remapped_g}), NULL) FROM {from_join_sql} WHERE ({remapped_g}) IS NOT NULL"
            )
            null_arms.append(f"EXISTS (SELECT 1 FROM {from_join_sql} WHERE ({remapped_g}) IS NULL)")
        lhs_e = lhs_exprs[0]
        return (
            f"({lhs_e} IN (\n        " + "\n        UNION\n        ".join(key_arms) + "\n    )"
            f" OR ({lhs_e} IS NULL AND (" + " OR ".join(null_arms) + ")))"
        )

    def _tier2_on_collations_uniform(
        self,
        join_quals: Dict[str, int],
        unqual_col_to_join: Dict[str, int],
        schemas_by_idx: List[Optional[TableSchema]],
    ) -> bool:
        """Whether every column the ON conditions read has one collation (and none is overridden).

        SQLite builds an automatic index on a join column with the collation of the first
        equality term it picks, so a column compared under two collations (``a.k = b.k`` binary
        and ``b.k = c.k`` NOCASE) can be probed under the wrong one and miss rows. The key-set
        join of the sargable predicates lets the planner choose such a plan; with mixed
        collations the correlated predicate, which keeps the written join, is used instead."""
        collations: Set[str] = set()
        for j in self.view.joins:
            if not j.on_condition:
                continue
            try:
                ast = parse_sql_ast(j.on_condition, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return False
            if ast.find(sqlglot_exp.Collate) is not None:
                return False
            for col in ast.find_all(sqlglot_exp.Column):
                resolved = self._tier2_resolve_col(col, join_quals, unqual_col_to_join, schemas_by_idx)
                if resolved is None:
                    return False
                collations.add(resolved[1].collation or "BINARY")
        return len(collations) <= 1

    def _tier2_sargable_single_key_preds(
        self,
        base_t: str,
        group_mv_cols: List[Tuple[str, str]],
        lhs_table_alias: Optional[str],
        record_prefixes: Sequence[str],
    ) -> Optional[Tuple[str, str, str]]:
        """Build sargable uncorrelated ``(non_null_in_pred, null_exists_pred)``
        for a single-column Tier 2 join group/partition key on SQLite/MySQL/MariaDB.

        Splitting the non-NULL ``IN (SELECT ...)`` predicate from the NULL
        ``lhs IS NULL AND EXISTS (...)`` predicate avoids both correlated
        ``EXISTS`` full scans and ``OR``-across-``IN``-and-``IS NULL`` index
        defeats, turning O(store + table) per-row trigger scans into O(1)
        index lookups on SQLite, MySQL, and MariaDB.
        """
        if self.dialect not in (Dialect.SQLITE, Dialect.MYSQL):
            return None
        if len(group_mv_cols) != 1 or len(self.view.joins) <= 1:
            return None
        if base_t.lower() in self._tier2_subquery_tables():
            return None
        matching_joins = [
            (idx, j)
            for idx, j in enumerate(self.view.joins)
            if j.table_name.lower() == base_t.lower()
        ]
        if len(matching_joins) != 1:
            return None
        (
            join_quals,
            unqual_col_to_join,
            schemas_by_idx,
            nullable_join_indices,
            has_fk_cascade,
            has_natural_join,
        ) = self._tier2_join_graph_info()
        if has_fk_cascade or has_natural_join:
            return None
        if self.dialect == Dialect.SQLITE and not self._tier2_on_collations_uniform(
            join_quals, unqual_col_to_join, schemas_by_idx
        ):
            return None

        target_idx, _target_join = matching_joins[0]
        g_expr, mv_col = group_mv_cols[0]
        # Only rewrite the join-lookup case; direct-owned keys already compare
        # directly against OLD/NEW without a join subquery.
        if (
            self._tier2_ast_rewrite_single_join(
                g_expr, target_idx, record_prefixes[0], join_quals, unqual_col_to_join, schemas_by_idx
            )
            is not None
        ):
            return None

        nullified_indices = self._tier2_nullified_join_indices(
            target_idx, nullable_join_indices, join_quals, unqual_col_to_join, schemas_by_idx
        )
        if nullified_indices is None:
            return None

        raw_tables, outer_aliases = self._tier2_raw_join_metadata()
        if lhs_table_alias:
            lhs_e = f"{lhs_table_alias}.{self._q(mv_col)}"
        else:
            qual_g = self._tier2_ast_qualify_outer(
                g_expr, join_quals, unqual_col_to_join, schemas_by_idx, outer_aliases
            )
            if qual_g is None:
                return None
            lhs_e = f"({qual_g})"

        ts_target = self._schemas_lower[base_t.lower()]
        alias_by_idx = {idx: f"__mv_j_{idx}" for idx in range(len(self.view.joins))}
        remapped_g = self._tier2_ast_remap_and_nullify(
            g_expr, alias_by_idx, set(), join_quals, unqual_col_to_join, schemas_by_idx
        )
        if remapped_g is None:
            return None
        unmatched_g: Optional[str] = None
        if nullified_indices:
            unmatched_g = self._tier2_ast_remap_and_nullify(
                g_expr, alias_by_idx, nullified_indices, join_quals, unqual_col_to_join, schemas_by_idx
            )
            if unmatched_g is None:
                return None

        non_null_arms: List[str] = []
        null_arms: List[str] = []
        for rec_pfx in record_prefixes:
            inline_row_table = self._trigger_row_derived_table(ts_target, rec_pfx, alias_by_idx[target_idx])
            from_join_sql = self._tier2_build_inner_from_sql(
                target_idx,
                inline_row_table,
                alias_by_idx,
                raw_tables,
                join_quals,
                unqual_col_to_join,
                schemas_by_idx,
            )
            if from_join_sql is None:
                return None
            # On SQLite, backing-table key columns have BLOB (no) affinity;
            # wrapping the subquery projection in COALESCE(expr, NULL) strips
            # source-column affinity so SQLite uses the backing table's index
            # on `store.k IN (SELECT ...)` instead of falling back to SCAN store.
            proj_g = (
                f"COALESCE(({remapped_g}), NULL)"
                if self.dialect == Dialect.SQLITE and lhs_table_alias is not None
                else f"({remapped_g})"
            )
            # On MySQL/MariaDB, DISTINCT in the single-arm derived table prevents
            # derived_merge from collapsing the key set back into an outer table scan.
            dist_kw = "DISTINCT " if self.dialect == Dialect.MYSQL and len(record_prefixes) == 1 else ""
            non_null_arms.append(
                f"SELECT {dist_kw}{proj_g} AS __mv_k FROM {from_join_sql} WHERE ({remapped_g}) IS NOT NULL"
            )
            null_arms.append(
                f"EXISTS (SELECT 1 FROM {from_join_sql} WHERE ({remapped_g}) IS NULL)"
            )
            if unmatched_g is not None and unmatched_g != remapped_g:
                if unmatched_g.strip().upper() != "NULL":
                    proj_u = (
                        f"COALESCE(({unmatched_g}), NULL)"
                        if self.dialect == Dialect.SQLITE and lhs_table_alias is not None
                        else f"({unmatched_g})"
                    )
                    non_null_arms.append(
                        f"SELECT {proj_u} AS __mv_k FROM {from_join_sql} WHERE ({unmatched_g}) IS NOT NULL"
                    )
                null_arms.append(
                    f"EXISTS (SELECT 1 FROM {from_join_sql} WHERE ({unmatched_g}) IS NULL)"
                )

        union_sql = "\n        UNION\n        ".join(non_null_arms)
        if self.dialect == Dialect.MYSQL:
            non_null_pred = (
                f"{lhs_e} IN (\n"
                f"        SELECT __mv_k FROM (\n"
                f"        {union_sql}\n"
                f"        ) AS __mv_keys\n"
                f"    )"
            )
        else:
            non_null_pred = f"{lhs_e} IN (\n        {union_sql}\n    )"
        null_cond = null_arms[0] if len(null_arms) == 1 else "(" + " OR ".join(null_arms) + ")"
        null_pred = f"{lhs_e} IS NULL AND {null_cond}"
        return non_null_pred, null_pred, union_sql

    def _build_tier2_triggers_for_table(
        self,
        view_name: str,
        mv_table: str,
        base_t: str,
        target_cols: List[str],
        group_mv_cols: List[Tuple[str, str]],
        source_query_sql: str,
        group_col_types: Optional[Dict[str, str]] = None,
        uses_group_buckets: bool = False,
        pg_bracket_source_bit: Optional[int] = None,
        pg_bracket_override: Optional[PgStatementBracket] = None,
    ) -> Tuple[List[str], List[str], List[str]]:
        q_target_cols = [self._q(c) for c in target_cols]
        cols_csv = ", ".join(q_target_cols)
        src_cols_csv = ", ".join(f"__mv_src.{self._q(c)}" for c in target_cols)
        pg_alias_list = f" ({cols_csv})" if self.dialect == Dialect.POSTGRES else ""

        pred_mv_old = self._group_scope_predicate_for_table(
            base_t, group_mv_cols, mv_table, "OLD"
        )
        pred_mv_new = self._group_scope_predicate_for_table(
            base_t, group_mv_cols, mv_table, "NEW"
        )
        if pred_mv_old:
            pred_mv_old = self._mysql_apply_locking_read(pred_mv_old)
        if pred_mv_new:
            pred_mv_new = self._mysql_apply_locking_read(pred_mv_new)
        can_push_down = self._can_push_down_group_filter_into_where()

        src_q_trig = self._mysql_apply_locking_read(source_query_sql)
        full_refresh = [
            f"DELETE FROM {mv_table};",
            f"INSERT INTO {mv_table} ({cols_csv})\n"
            f"    SELECT {src_cols_csv} FROM (\n{src_q_trig}\n    ) AS __mv_src{pg_alias_list};",
        ]

        if pred_mv_old and pred_mv_new:
            sarg_mv_ins = self._tier2_sargable_single_key_preds(base_t, group_mv_cols, mv_table, ("NEW",))
            sarg_mv_del = self._tier2_sargable_single_key_preds(base_t, group_mv_cols, mv_table, ("OLD",))
            sarg_mv_upd = self._tier2_sargable_single_key_preds(base_t, group_mv_cols, mv_table, ("OLD", "NEW"))
            if sarg_mv_ins and sarg_mv_del and sarg_mv_upd:
                q_mv_k = f"{mv_table}.{self._q(group_mv_cols[0][1])}"

                def _sarg_stmts(
                    mv_triple: Tuple[str, str, str],
                    rec_pfxs: Sequence[str],
                ) -> List[str]:
                    mv_null = self._mysql_apply_locking_read(mv_triple[1])
                    if self.dialect == Dialect.MYSQL:
                        # Multi-table DELETE ... INNER JOIN (derived) uses the store's
                        # key index on MariaDB 10.11 as well as 11.8+/MySQL 8.4+
                        # (MariaDB 10.11 does not semi-join single-table DELETE ... IN).
                        del_keys = self._mysql_apply_locking_read(mv_triple[2])
                        del_non_null = (
                            f"DELETE {mv_table} FROM {mv_table}\n"
                            f"    INNER JOIN (\n"
                            f"        {del_keys}\n"
                            f"    ) AS __mv_keys ON {q_mv_k} = __mv_keys.__mv_k;"
                        )
                    else:
                        mv_in = self._mysql_apply_locking_read(mv_triple[0])
                        del_non_null = f"DELETE FROM {mv_table} WHERE {mv_in};"
                    stmts = [
                        del_non_null,
                        f"DELETE FROM {mv_table} WHERE {mv_null};",
                    ]
                    if can_push_down:
                        inner_triple = self._tier2_sargable_single_key_preds(base_t, group_mv_cols, None, rec_pfxs)
                        assert inner_triple is not None
                        q_in = self._mysql_apply_locking_read(
                            self._inject_where_into_source_query(source_query_sql, inner_triple[0])
                        )
                        q_null = self._mysql_apply_locking_read(
                            self._inject_where_into_source_query(source_query_sql, inner_triple[1])
                        )
                        stmts.append(f"INSERT INTO {mv_table} ({cols_csv})\n    {q_in};")
                        stmts.append(f"INSERT INTO {mv_table} ({cols_csv})\n    {q_null};")
                    else:
                        src_triple = self._tier2_sargable_single_key_preds(base_t, group_mv_cols, "__mv_src", rec_pfxs)
                        assert src_triple is not None
                        src_in = self._mysql_apply_locking_read(src_triple[0])
                        src_null = self._mysql_apply_locking_read(src_triple[1])
                        stmts.append(
                            f"INSERT INTO {mv_table} ({cols_csv})\n"
                            f"    SELECT {src_cols_csv} FROM (\n{src_q_trig}\n    ) AS __mv_src{pg_alias_list}\n"
                            f"    WHERE {src_in};"
                        )
                        stmts.append(
                            f"INSERT INTO {mv_table} ({cols_csv})\n"
                            f"    SELECT {src_cols_csv} FROM (\n{src_q_trig}\n    ) AS __mv_src{pg_alias_list}\n"
                            f"    WHERE {src_null};"
                        )
                    return stmts

                ins_stmts = _sarg_stmts(sarg_mv_ins, ("NEW",))
                del_stmts = _sarg_stmts(sarg_mv_del, ("OLD",))
                upd_coalesced_stmts = _sarg_stmts(sarg_mv_upd, ("OLD", "NEW"))
            else:
                pred_inner_old = pred_inner_new = None
                if can_push_down:
                    pred_inner_old = self._group_scope_predicate_for_table(
                        base_t, group_mv_cols, None, "OLD"
                    )
                    pred_inner_new = self._group_scope_predicate_for_table(
                        base_t, group_mv_cols, None, "NEW"
                    )
                    # Only MariaDB may decline the pushdown (see the cache note in the predicate builder); on every
                    # other engine a push-down-capable shape always has its predicates.
                    assert (pred_inner_old and pred_inner_new) or self.subdialect == EngineSubdialect.MARIADB, (
                        f"no group-scope pushdown predicate for table {base_t!r}"
                    )
                if pred_inner_old and pred_inner_new:
                    q_ins = self._mysql_apply_locking_read(
                        self._inject_where_into_source_query(source_query_sql, pred_inner_new)
                    )
                    q_del = self._mysql_apply_locking_read(
                        self._inject_where_into_source_query(source_query_sql, pred_inner_old)
                    )
                    q_upd = self._mysql_apply_locking_read(
                        self._inject_where_into_source_query(
                            source_query_sql, f"({pred_inner_old}) OR ({pred_inner_new})"
                        )
                    )
                    ins_stmts = [
                        f"DELETE FROM {mv_table} WHERE {pred_mv_new};",
                        f"INSERT INTO {mv_table} ({cols_csv})\n    {q_ins};",
                    ]
                    del_stmts = [
                        f"DELETE FROM {mv_table} WHERE {pred_mv_old};",
                        f"INSERT INTO {mv_table} ({cols_csv})\n    {q_del};",
                    ]
                    upd_coalesced_stmts = [
                        f"DELETE FROM {mv_table} WHERE ({pred_mv_old}) OR ({pred_mv_new});",
                        f"INSERT INTO {mv_table} ({cols_csv})\n    {q_upd};",
                    ]
                else:
                    pred_src_old = self._group_scope_predicate_for_table(
                        base_t, group_mv_cols, "__mv_src", "OLD"
                    )
                    pred_src_new = self._group_scope_predicate_for_table(
                        base_t, group_mv_cols, "__mv_src", "NEW"
                    )
                    assert pred_src_old and pred_src_new
                    pred_src_old = self._mysql_apply_locking_read(pred_src_old)
                    pred_src_new = self._mysql_apply_locking_read(pred_src_new)
                    ins_stmts = [
                        f"DELETE FROM {mv_table} WHERE {pred_mv_new};",
                        f"INSERT INTO {mv_table} ({cols_csv})\n"
                        f"    SELECT {src_cols_csv} FROM (\n{src_q_trig}\n    ) AS __mv_src{pg_alias_list}\n"
                        f"    WHERE {pred_src_new};",
                    ]
                    del_stmts = [
                        f"DELETE FROM {mv_table} WHERE {pred_mv_old};",
                        f"INSERT INTO {mv_table} ({cols_csv})\n"
                        f"    SELECT {src_cols_csv} FROM (\n{src_q_trig}\n    ) AS __mv_src{pg_alias_list}\n"
                        f"    WHERE {pred_src_old};",
                    ]
                    upd_coalesced_stmts = [
                        f"DELETE FROM {mv_table} WHERE ({pred_mv_old}) OR ({pred_mv_new});",
                        f"INSERT INTO {mv_table} ({cols_csv})\n"
                        f"    SELECT {src_cols_csv} FROM (\n{src_q_trig}\n    ) AS __mv_src{pg_alias_list}\n"
                        f"    WHERE ({pred_src_old}) OR ({pred_src_new});",
                    ]
            upd_old_stmts = []
            upd_new_stmts = upd_coalesced_stmts
        else:
            if self.dialect != Dialect.POSTGRES and base_t not in self._tier2_full_refresh_tables:
                self._tier2_full_refresh_tables.append(base_t)
            ins_stmts = full_refresh
            del_stmts = full_refresh
            upd_old_stmts = []
            upd_new_stmts = full_refresh

        pg_ai_body: Optional[str] = None
        pg_ad_body: Optional[str] = None
        pg_au_body: Optional[str] = None
        pg_bracket: Optional[PgStatementBracket] = None
        pg_trunc_stmts = full_refresh
        if self.dialect == Dialect.POSTGRES:
            pg_bodies = self._pg_group_scoped_bodies(
                base_t, mv_table, cols_csv, src_cols_csv, group_mv_cols, source_query_sql,
                can_push_down, full_refresh, group_col_types or {},
                uses_group_buckets=uses_group_buckets,
            )
            pg_ai_body, pg_au_body, pg_ad_body = pg_bodies["INSERT"], pg_bodies["UPDATE"], pg_bodies["DELETE"]
            # TRUNCATE recomputes everything: lock all buckets when group-scoped
            # writers exist, otherwise only row 0.
            pg_trunc_stmts = [self._pg_view_lock_stmt(all_buckets=uses_group_buckets), *full_refresh]
            if pg_bracket_override is not None:
                pg_bracket = pg_bracket_override
            elif pg_bracket_source_bit is not None:
                pg_bracket = PgStatementBracket(
                    lock_table=self._pg_view_lock_table(),
                    source_bit=pg_bracket_source_bit,
                    overlap_refresh_sql="\n".join(pg_trunc_stmts),
                    overlap_lock_sql=self._pg_view_lock_stmt(all_buckets=uses_group_buckets),
                )

        return self._emit_dialect_triggers_for_table(
            view_name=view_name,
            base_t=base_t,
            ins_stmts=ins_stmts,
            del_stmts=del_stmts,
            upd_old_stmts=upd_old_stmts,
            upd_new_stmts=upd_new_stmts,
            trunc_stmts=pg_trunc_stmts,
            pg_ai_body=pg_ai_body,
            pg_ad_body=pg_ad_body,
            pg_au_body=pg_au_body,
            pg_bracket=pg_bracket,
            mysql_statement_guard=self._mysql_cross_source_join_guard(),
        )


    def _pg_group_scope_keys(
        self, base_t: str, group_mv_cols: List[Tuple[str, str]], signed_sql: str
    ) -> Optional[Tuple[str, List[str]]]:
        """``(FROM clause, key expressions)`` listing the group keys a statement
        on ``base_t`` affects (PostgreSQL), or ``None`` when they cannot be
        derived from the delta (the caller recomputes the whole view).

        Mirrors ``_group_scope_predicate_for_table``: single-source views and
        keys owned by ``base_t`` read them from the signed rows; otherwise the
        signed rows replace ``base_t`` in the view's join graph. An outer join
        whose nullable side includes ``base_t`` also emits the NULL-extended
        group keys (including ``COALESCE``/expression keys and chained outer
        joins).
        """
        if not group_mv_cols:
            return None
        if len(self.view.joins) <= 1 and base_t.lower() != self.view.base_table.lower():
            semijoin_key_tuples = self._tier2_semijoin_key_cols_for_table(base_t, group_mv_cols)
            if semijoin_key_tuples is None:
                return None
            rec = "__mv_d"
            signed_from = f"(\n        {signed_sql}\n        ) AS {rec}"
            if len(semijoin_key_tuples) == 1:
                return signed_from, [f"{rec}.{self._q(b_col)}" for b_col in semijoin_key_tuples[0]]
            sj_branches = [
                f"SELECT {', '.join(f'{rec}.{self._q(b_col)} AS __mv_k{i}' for i, b_col in enumerate(kt))} FROM {signed_from}"
                for kt in semijoin_key_tuples
            ]
            sj_from = "(\n        " + "\n        UNION ALL\n        ".join(sj_branches) + "\n        ) AS __mv_kk"
            return sj_from, [f"__mv_kk.__mv_k{i}" for i in range(len(group_mv_cols))]
        if base_t.lower() in self._tier2_subquery_tables():
            return None
        rec = "__mv_d"
        signed_from = f"(\n        {signed_sql}\n        ) AS {rec}"
        if len(self.view.joins) <= 1:
            return signed_from, [self._rewrite_expr_for_record(g, rec) for g, _ in group_mv_cols]

        matching_joins = [
            (idx, j)
            for idx, j in enumerate(self.view.joins)
            if j.table_name.lower() == base_t.lower()
        ]
        if not matching_joins:
            return None

        (
            join_quals,
            unqual_col_to_join,
            schemas_by_idx,
            nullable_join_indices,
            has_fk_cascade,
            has_natural_join,
        ) = self._tier2_join_graph_info()
        if has_natural_join:
            return None

        alias_by_idx = {idx: f"__mv_j_{idx}" for idx in range(len(self.view.joins))}
        raw_tables, _outer_aliases = self._tier2_raw_join_metadata()
        key_branches: List[str] = []

        for target_idx, _target_join in matching_joins:
            nullified_indices = self._tier2_nullified_join_indices(
                target_idx, nullable_join_indices, join_quals, unqual_col_to_join, schemas_by_idx
            )
            if nullified_indices is None:
                return None

            owned_exprs: List[str] = []
            all_owned = True
            for g_expr, _mv_col in group_mv_cols:
                rewritten = self._tier2_ast_rewrite_single_join(
                    g_expr, target_idx, rec, join_quals, unqual_col_to_join, schemas_by_idx
                )
                if rewritten is None:
                    all_owned = False
                    break
                owned_exprs.append(rewritten)

            if all_owned and owned_exprs:
                sel_owned = ", ".join(f"({k}) AS __mv_k{i}" for i, k in enumerate(owned_exprs))
                key_branches.append(f"SELECT {sel_owned} FROM {signed_from}")
                if nullified_indices:
                    unmatched_exprs: List[str] = []
                    for g_expr, _mv_col in group_mv_cols:
                        u_e = self._tier2_ast_remap_and_nullify(
                            g_expr, None, nullified_indices, join_quals, unqual_col_to_join, schemas_by_idx
                        )
                        if u_e is None:
                            return None
                        unmatched_exprs.append(u_e)
                    sel_unmatched = ", ".join(
                        f"({k}) AS __mv_k{i}" for i, k in enumerate(unmatched_exprs)
                    )
                    key_branches.append(
                        f"SELECT {sel_unmatched} WHERE EXISTS (SELECT 1 FROM {signed_from})"
                    )
                continue

            if has_fk_cascade or len(matching_joins) > 1:
                return None

            inline_row_table = f"(\n        {signed_sql}\n        ) AS {alias_by_idx[target_idx]}"
            from_join_sql = self._tier2_build_inner_from_sql(
                target_idx,
                inline_row_table,
                alias_by_idx,
                raw_tables,
                join_quals,
                unqual_col_to_join,
                schemas_by_idx,
            )
            if from_join_sql is None:
                return None

            matched_exprs: List[str] = []
            unmatched_exprs = []
            any_diff = False
            for g_expr, _mv_col in group_mv_cols:
                remapped_g = self._tier2_ast_remap_and_nullify(
                    g_expr, alias_by_idx, set(), join_quals, unqual_col_to_join, schemas_by_idx
                )
                if remapped_g is None:
                    return None
                matched_exprs.append(remapped_g)
                if nullified_indices:
                    u_g = self._tier2_ast_remap_and_nullify(
                        g_expr, alias_by_idx, nullified_indices, join_quals, unqual_col_to_join, schemas_by_idx
                    )
                    if u_g is None:
                        return None
                    unmatched_exprs.append(u_g)
                    if u_g != remapped_g:
                        any_diff = True

            sel_matched = ", ".join(f"({k}) AS __mv_k{i}" for i, k in enumerate(matched_exprs))
            key_branches.append(f"SELECT {sel_matched} FROM {from_join_sql}")
            if nullified_indices and any_diff:
                sel_unmatched = ", ".join(
                    f"({k}) AS __mv_k{i}" for i, k in enumerate(unmatched_exprs)
                )
                key_branches.append(f"SELECT {sel_unmatched} FROM {from_join_sql}")

        if not key_branches:
            return None
        from_sql = "(\n        " + "\n        UNION ALL\n        ".join(key_branches) + "\n        ) AS __mv_kk"
        return from_sql, [f"__mv_kk.__mv_k{i}" for i in range(len(group_mv_cols))]

    def _pg_group_scoped_body_for_signed(
        self,
        base_t: str,
        mv_table: str,
        cols_csv: str,
        src_cols_csv: str,
        group_mv_cols: List[Tuple[str, str]],
        source_query_sql: str,
        can_push_down: bool,
        full_refresh: List[str],
        signed_sql: str,
        group_col_types: Optional[Dict[str, str]] = None,
        uses_group_buckets: bool = False,
    ) -> str:
        """Build one PostgreSQL group-scoped recompute body for a given signed-rows SELECT."""
        refresh = "\n".join([self._pg_view_lock_stmt(all_buckets=uses_group_buckets), *full_refresh])
        lock_t = self._pg_view_lock_table()
        col_types_map = group_col_types or {}
        src_lhs_push: Optional[List[str]] = None
        if len(self.view.joins) > 1:
            jq_pg, uq_pg, sb_pg, _, _, _ = self._tier2_join_graph_info()
            _, outer_aliases_pg = self._tier2_raw_join_metadata()
            qual_list = [
                self._tier2_ast_qualify_outer(g, jq_pg, uq_pg, sb_pg, outer_aliases_pg)
                for g, _ in group_mv_cols
            ]
            if all(q is not None for q in qual_list):
                src_lhs_push = [f"({q})" for q in qual_list if q is not None]
        else:
            src_lhs_push = [f"({g})" for g, _ in group_mv_cols]
        if can_push_down and src_lhs_push is None:
            if base_t not in self._tier2_full_refresh_tables:
                self._tier2_full_refresh_tables.append(base_t)
            return refresh

        key_uses_in = [
            ("[]" in dt or dt.strip().upper() in ("ARRAY", "USER-DEFINED"))
            for dt in (col_types_map.get(mv_c.lower(), "") for _g, mv_c in group_mv_cols)
        ]

        got = self._pg_group_scope_keys(base_t, group_mv_cols, signed_sql)
        if got is None:
            if base_t not in self._tier2_full_refresh_tables:
                self._tier2_full_refresh_tables.append(base_t)
            return refresh
        from_sql, keys = got
        n = len(keys)
        sel = ", ".join(f"{k} AS __mv_k{i}" for i, k in enumerate(keys))
        kset = f"(SELECT DISTINCT {sel} FROM {from_sql}) AS __mv_kset"
        kcols = [f"__mv_kset.__mv_k{i}" for i in range(n)]
        no_null = " AND ".join(f"{k} IS DISTINCT FROM NULL" for k in kcols)
        any_null = " OR ".join(f"{k} IS NOT DISTINCT FROM NULL" for k in kcols)
        if len(self.view.joins) > 1:
            stmts = [self._pg_view_lock_stmt()]
        elif base_t.lower() != self.view.base_table.lower():
            # Subquery-table writes serialize against outer-table group buckets
            # by locking all buckets 0..PG_GROUP_LOCK_BUCKETS in ascending
            # order (safe even if outer and subquery keys have different SQL
            # types), while still recomputing only the affected group(s) below.
            stmts = [self._pg_view_lock_stmt(all_buckets=uses_group_buckets)]
        elif self._pg_group_keys_have_nondet_collation([g for g, _ in group_mv_cols]):
            # Under a nondeterministic collation, canonical key text differs for
            # equal spellings ('A' vs 'a'), whereas PostgreSQL's built-in
            # hash_record_extended(ROW(...), 0) hashes via the column/expression
            # collation's sort key (ICU strnxfrm), mapping equal keys to the same
            # lock bucket. Only use hash_record_extended when every key column is
            # a built-in scalar (or array thereof) guaranteed to have a hash
            # opclass; for custom composites/domains/ranges (which may nest
            # non-hashable fields like json/xml/geometric types), fall back to
            # the whole-view lock so runtime hashing can never fail with 42883.
            hashable_scalar_bases = {
                "TEXT", "VARCHAR", "CHARACTER VARYING", "CHAR", "CHARACTER", "BPCHAR",
                "CITEXT", "NAME",
                "SMALLINT", "INT2", "INT", "INT4", "INTEGER", "BIGINT", "INT8",
                "NUMERIC", "DECIMAL", "REAL", "FLOAT4", "FLOAT8", "DOUBLE PRECISION",
                "BOOL", "BOOLEAN", "BYTEA", "UUID", "OID", "JSONB",
                "DATE", "TIME", "TIME WITHOUT TIME ZONE", "TIMETZ", "TIME WITH TIME ZONE",
                "TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE", "TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE",
                "INTERVAL", "INET", "CIDR", "MACADDR", "MACADDR8",
                "INT4RANGE", "INT8RANGE", "NUMRANGE", "TSRANGE", "TSTZRANGE", "DATERANGE",
                "INT4MULTIRANGE", "INT8MULTIRANGE", "NUMMULTIRANGE",
                "TSMULTIRANGE", "TSTZMULTIRANGE", "DATEMULTIRANGE",
            }
            all_hashable = True
            for _g, mv_c in group_mv_cols:
                dt_ref = pg_type_ref(col_types_map.get(mv_c.lower(), ""))
                if dt_ref is None or dt_ref.words not in hashable_scalar_bases:
                    all_hashable = False
                    break
            if all_hashable and self.engine_version.at_least((14, 0)):
                mask = PG_GROUP_LOCK_BUCKETS - 1
                lock_bucket_expr = f"((pg_catalog.hash_record_extended(ROW({', '.join(kcols)}), 0) & {mask}) + 1)"
                stmts = [
                    f"INSERT INTO {lock_t} (__mv_id, __mv_n)\n"
                    f"    SELECT DISTINCT {lock_bucket_expr}, 1 FROM {kset}\n"
                    f"    ORDER BY 1\n"
                    f"    ON CONFLICT (__mv_id) DO UPDATE SET __mv_n = {lock_t}.__mv_n + 1;"
                ]
            else:
                stmts = [self._pg_view_lock_stmt(all_buckets=uses_group_buckets)]
        else:
            canon = self._canonical_group_pk_expr(kcols)
            stmts = [
                f"INSERT INTO {lock_t} (__mv_id, __mv_n)\n"
                f"    SELECT DISTINCT {self._pg_group_lock_id_sql(canon)}, 1 FROM {kset}\n"
                f"    ORDER BY 1\n"
                f"    ON CONFLICT (__mv_id) DO UPDATE SET __mv_n = {lock_t}.__mv_n + 1;"
            ]

        def _match_nonnull(lhs: List[str]) -> str:
            conds = [
                (
                    f"{l} IN (SELECT __mv_kset.__mv_k{i} FROM {kset} WHERE {no_null})"
                    if key_uses_in[i]
                    else f"{l} = ANY (ARRAY(SELECT __mv_kset.__mv_k{i} FROM {kset} WHERE {no_null}))"
                )
                for i, l in enumerate(lhs)
            ]
            if n > 1:
                conds.append(f"({', '.join(lhs)}) IN (SELECT {', '.join(kcols)} FROM {kset} WHERE {no_null})")
            return " AND ".join(conds)

        def _match_null(lhs: List[str]) -> str:
            eq = " AND ".join(
                f"({l} = {k} OR ({l} IS NOT DISTINCT FROM NULL AND {k} IS NOT DISTINCT FROM NULL))"
                for l, k in zip(lhs, kcols)
            )
            return (
                f"EXISTS (SELECT 1 FROM {kset} WHERE {any_null})\n"
                f"    AND EXISTS (SELECT 1 FROM {kset} WHERE ({any_null}) AND {eq})"
            )

        mv_lhs = [f"{mv_table}.{self._q(mv_c)}" for _g, mv_c in group_mv_cols]
        src_lhs_out = [f"__mv_src.{self._q(mv_c)}" for _g, mv_c in group_mv_cols]
        for match in (_match_nonnull, _match_null):
            stmts.append(f"DELETE FROM {mv_table}\n    WHERE {match(mv_lhs)};")
        for match in (_match_nonnull, _match_null):
            if can_push_down and src_lhs_push is not None:
                q = self._inject_where_into_source_query(source_query_sql, match(src_lhs_push))
                stmts.append(f"INSERT INTO {mv_table} ({cols_csv})\n    {q};")
            else:
                stmts.append(
                    f"INSERT INTO {mv_table} ({cols_csv})\n"
                    f"    SELECT {src_cols_csv} FROM (\n{source_query_sql}\n    ) AS __mv_src ({cols_csv})\n"
                    f"    WHERE {match(src_lhs_out)};"
                )
        return "\n".join(stmts)

    def _pg_group_scoped_bodies(
        self,
        base_t: str,
        mv_table: str,
        cols_csv: str,
        src_cols_csv: str,
        group_mv_cols: List[Tuple[str, str]],
        source_query_sql: str,
        can_push_down: bool,
        full_refresh: List[str],
        group_col_types: Optional[Dict[str, str]] = None,
        uses_group_buckets: bool = False,
    ) -> Dict[str, str]:
        """PostgreSQL statement-level bodies for group-scoped recompute.

        1. Single-source group-scoped writers lock only the bounded hash
           buckets (``1..PG_GROUP_LOCK_BUCKETS``) of their affected groups in
           ascending bucket-id order, with no ``FOR SHARE`` lock on row 0
           (eliminating MultiXactId allocations and bounding the lock table at
           ``PG_GROUP_LOCK_BUCKETS + 1`` rows). Whole-view recomputes on such a
           view (``TRUNCATE`` or a source whose affected groups cannot be
           derived) lock all rows ``0..PG_GROUP_LOCK_BUCKETS`` in ascending
           order, symmetrically excluding group writers under READ COMMITTED,
           REPEATABLE READ, and SERIALIZABLE.
        2. Delete and re-insert the affected groups in later statements,
           matching keys with index-usable predicates: ``col = ANY(ARRAY(...))``
           for scalar keys without NULLs (``IN (SELECT ...)`` for array /
           user-defined types that PostgreSQL forbids in ``ARRAY(...)``), and a
           separate statement for keys with a NULL part, guarded so it does no
           work when there is none.
        """
        return {
            event: self._pg_group_scoped_body_for_signed(
                base_t,
                mv_table,
                cols_csv,
                src_cols_csv,
                group_mv_cols,
                source_query_sql,
                can_push_down,
                full_refresh,
                self._pg_signed_rows_sql(event, base_t),
                group_col_types=group_col_types,
                uses_group_buckets=uses_group_buckets,
            )
            for event in ("INSERT", "UPDATE", "DELETE")
        }

    def _tier2_norm_expr(self, expr: str) -> str:
        """Canonicalize an expression via sqlglot AST for matching GROUP BY keys
        to projected SELECT items regardless of whitespace/formatting."""
        try:
            return parse_sql_ast(expr, dialect=self.dialect).sql(dialect=_sqlglot_dialect(self.dialect)).lower()
        except sqlglot.errors.SqlglotError:
            return expr.strip().lower()

    # Exact, fixed-width MySQL/MariaDB storage types whose primary-key equality
    # is GROUP BY's equality. FLOAT/DOUBLE (``-0.0`` vs ``0.0``), TIMESTAMP
    # (session time-zone conversion) and character types (collations, key length)
    # keep the hidden row id and the composite group index.
    _MYSQL_NATURAL_GROUP_KEY_TYPES = frozenset(
        {
            sqlglot_exp.DataType.Type.TINYINT, sqlglot_exp.DataType.Type.UTINYINT,
            sqlglot_exp.DataType.Type.SMALLINT, sqlglot_exp.DataType.Type.USMALLINT,
            sqlglot_exp.DataType.Type.MEDIUMINT, sqlglot_exp.DataType.Type.UMEDIUMINT,
            sqlglot_exp.DataType.Type.INT, sqlglot_exp.DataType.Type.UINT,
            sqlglot_exp.DataType.Type.BIGINT, sqlglot_exp.DataType.Type.UBIGINT,
            sqlglot_exp.DataType.Type.DECIMAL, sqlglot_exp.DataType.Type.BOOLEAN,
            sqlglot_exp.DataType.Type.BIT, sqlglot_exp.DataType.Type.YEAR,
            sqlglot_exp.DataType.Type.DATE, sqlglot_exp.DataType.Type.TIME,
            sqlglot_exp.DataType.Type.DATETIME,
        }
    )

    def _mysql_natural_group_key_type(self, storage_type: str) -> bool:
        """True when a backing column of ``storage_type`` can be part of a natural
        group primary key (see ``_MYSQL_NATURAL_GROUP_KEY_TYPES``)."""
        try:
            parsed = sqlglot_exp.DataType.build(storage_type, dialect=_sqlglot_dialect(self.dialect))
        except sqlglot.errors.SqlglotError:
            return False
        return parsed.this in self._MYSQL_NATURAL_GROUP_KEY_TYPES

    def _name_unaliased_projections(self, sql: str, names: Sequence[str]) -> str:
        """``sql`` with every unaliased expression of its outer SELECT list
        given its backing column's name, so that maintenance can select it."""
        select = _find_top_level_token(sql, (SQLGlotTokenType.SELECT,), dialect=self.dialect)
        end = _find_top_level_token(sql, (SQLGlotTokenType.FROM,), dialect=self.dialect)
        assert select is not None and end is not None, sql
        items = _split_top_level(sql[select.end + 1 : end.start], ",", dialect=self.dialect)
        if len(items) != len(names):
            return sql  # an expanded star: its columns carry their own names
        for i, (item, name) in enumerate(zip(items, names)):
            node = parse_sql_ast(f"SELECT {item}", dialect=self.dialect).expressions[0]
            named = isinstance(node, sqlglot_exp.Alias) or (isinstance(node, sqlglot_exp.Column) and node.name == name)
            if not named and not node.is_star:
                items[i] = f"{item}\nAS {self._q(name)}"
        return f"{sql[: select.end + 1]} " + "\n, ".join(items) + f"\n{sql[end.start :]}"

    def _compile_tier2_group_scoped(self) -> MaterializedViewPlan:
        self._tier2_full_refresh_tables = []
        if self.dialect == Dialect.MYSQL and any(
            "FULL" in j.join_type.upper() for j in self.view.joins
        ):
            raise UnsupportedMaterializedViewError(
                "MySQL/MariaDB do not support FULL OUTER JOIN with GROUP BY or aggregation; "
                "rewrite as a UNION ALL of LEFT JOIN and RIGHT JOIN."
            )
        view_name = self.view.view_name
        mv_table = self._backing_table_name()
        user_columns = [it.alias for it in self.view.select_items]
        grp_exprs = self._tier2_scope_exprs()

        target_cols: List[str] = list(user_columns)
        group_mv_cols: List[Tuple[str, str]] = []
        hidden_grp_defs: List[Tuple[str, str, str]] = []

        non_agg_map: Dict[str, str] = {}
        is_multi_join = len(self.view.joins) > 1
        for it in self.view.select_items:
            if not it.is_aggregate:
                non_agg_map[it.raw_expr.strip().lower()] = it.alias
                non_agg_map[self._tier2_norm_expr(it.raw_expr)] = it.alias
                if it.source_col and not is_multi_join:
                    non_agg_map[it.source_col.lower()] = it.alias

        for idx_g, g_expr in enumerate(grp_exprs):
            g_low = g_expr.strip().lower()
            g_norm = self._tier2_norm_expr(g_expr)
            g_unq = (
                _unquote_ident(g_expr, dialect=self.dialect).lower()
                if (not is_multi_join and self._is_simple_col_ref(g_expr))
                else ""
            )
            if g_low in non_agg_map:
                mv_c = non_agg_map[g_low]
            elif g_norm in non_agg_map:
                mv_c = non_agg_map[g_norm]
            elif g_unq and g_unq in non_agg_map:
                mv_c = non_agg_map[g_unq]
            else:
                mv_c = f"__mv_grp_{idx_g}"
                target_cols.append(mv_c)
                if self.dialect == Dialect.SQLITE:
                    dt = "BLOB" + self._sqlite_key_collate_suffix(g_expr)
                else:
                    dt = self._infer_expr_storage_type(
                        SelectItem(raw_expr=g_expr, alias=mv_c, is_aggregate=False)
                    )
                    if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT":
                        dt = "VARCHAR(255)"
                if self.dialect == Dialect.MYSQL:
                    dt = dt + self._key_col_collate_suffix(g_expr, dt)
                hidden_grp_defs.append((mv_c, g_expr, dt))
            group_mv_cols.append((g_expr, mv_c))

        auto_grp_col_names = [mc for _, mc in group_mv_cols]
        indexed_cols_lower = self._indexed_column_names_lower(auto_grp_col_names)
        grp_mv_cols_lower = {mc.lower() for _, mc in group_mv_cols}

        col_defs_sql: List[str] = []
        col_types_by_lower: Dict[str, str] = {}
        col_types_by_pos: List[str] = []
        for it in self.view.select_items:
            if self.dialect == Dialect.SQLITE and (
                (
                    not it.is_aggregate
                    and (
                        it.alias.lower() in grp_mv_cols_lower
                        or self.view.has_cte
                        or self.view.has_compound_set_op
                        or self._lookup_col_def(it.raw_expr) is None
                    )
                )
                or (it.is_aggregate and it.agg_func is None)
            ):
                dt = "BLOB" + self._sqlite_key_collate_suffix(it.raw_expr)
            else:
                dt = self._infer_expr_storage_type(it)
            if self.dialect == Dialect.MYSQL and dt.upper() == "TEXT" and it.alias.lower() in indexed_cols_lower:
                dt = "VARCHAR(255)"
            if self.dialect == Dialect.MYSQL:
                dt = dt + self._key_col_collate_suffix(it.raw_expr, dt)
            col_types_by_lower[it.alias.lower()] = dt
            col_types_by_pos.append(dt)
            col_defs_sql.append(f"{self._q(it.alias)} {dt}")
        for mv_c, _, dt in hidden_grp_defs:
            col_types_by_lower[mv_c.lower()] = dt
            col_types_by_pos.append(dt)
            col_defs_sql.append(f"{self._q(mv_c)} {dt}")

        # InnoDB otherwise clusters this group-scoped store on a hidden 6-byte
        # row id and maintains the composite __grp index as a second index. A
        # single-table GROUP BY over provably NOT NULL, exact fixed-width
        # columns has a natural key: GROUP BY merges exactly the values the
        # primary key equates, so it can be the clustered key and every store
        # write touches one index instead of two.
        mysql_group_pk_cols: List[str] = []
        if (
            self.dialect == Dialect.MYSQL
            and len(self.view.joins) <= 1
            and not self.view.has_cte
            and not self.view.has_subquery_in_from
            and not self.view.has_compound_set_op
            # One store row per GROUP BY key: not a window-partition store, whose
            # scope columns repeat once per base row.
            and bool(self.view.group_by_cols)
            and not self.view.has_window_func
            and len(group_mv_cols) == len(self.view.group_by_cols)
            and 0 < len(group_mv_cols) <= 16
        ):
            for g_expr, mv_c in group_mv_cols:
                c_def = self._lookup_col_def(g_expr) if self._is_simple_col_ref(g_expr) else None
                if (
                    c_def is None
                    or not c_def.not_null
                    or c_def.generated
                    or not self._mysql_natural_group_key_type(col_types_by_lower.get(mv_c.lower(), ""))
                ):
                    mysql_group_pk_cols = []
                    break
                mysql_group_pk_cols.append(mv_c)
            if len({c.lower() for c in mysql_group_pk_cols}) != len(group_mv_cols):
                mysql_group_pk_cols = []
            if mysql_group_pk_cols:
                col_defs_sql.append(f"PRIMARY KEY ({', '.join(self._q(c) for c in mysql_group_pk_cols)})")

        backing_table_ddl = self._create_table_ddl(
            mv_table,
            col_defs_sql,
            is_backing_store=True,
            pk_cols=mysql_group_pk_cols or None,
        )
        index_ddls, index_names = self._build_all_index_ddls(
            mv_table=mv_table,
            auto_group_cols=auto_grp_col_names,
            has_pk_on_group_cols=bool(mysql_group_pk_cols),
        )
        reader_view_ddl, ro_trigs, ro_trig_names, ro_fn_names = (
            self._build_readonly_view_and_triggers(view_name, mv_table, user_columns)
        )

        raw_q = self._rewrite_sqlite_total_in_sql(self.view.raw_select_sql.strip().rstrip(";"))
        if self.dialect != Dialect.POSTGRES:  # which renames them by an alias list below
            raw_q = self._name_unaliased_projections(raw_q, user_columns)
        if hidden_grp_defs:
            tok_from = _find_top_level_token(raw_q, (SQLGlotTokenType.FROM,), dialect=self.dialect)
            assert tok_from is not None
            extra_sel = ", ".join(f"{g_e} AS {self._q(mv_c)}" for mv_c, g_e, _ in hidden_grp_defs)
            source_query_sql = f"{raw_q[:tok_from.start].rstrip()}, {extra_sel} {raw_q[tok_from.start:]}"
        else:
            source_query_sql = raw_q
        source_query_sql = self._mysql_inject_big_result_if_needed(source_query_sql)

        q_target_cols = [self._q(c) for c in target_cols]
        cols_csv = ", ".join(q_target_cols)
        pg_alias_list = f" ({cols_csv})" if self.dialect == Dialect.POSTGRES else ""
        initial_populate_sql = (
            f"INSERT INTO {mv_table} ({cols_csv})\n"
            f"SELECT {cols_csv} FROM (\n{source_query_sql}\n) AS __mv_init{pg_alias_list};"
        )
        ord_t2 = ", ".join(
            self._pg_offset_order_expr(c, col_types_by_pos[k - 1] if k - 1 < len(col_types_by_pos) else "", k)
            for k, c in enumerate(target_cols, start=1)
        )
        inc_spec = IncrementalBackfillSpec(
            mode="offset_batch",
            offset_insert_template=bound_sql(
                f"INSERT INTO {mv_table} ({cols_csv})\n"
                f"SELECT {cols_csv} FROM (\n{source_query_sql}\n) AS __mv_init{pg_alias_list}\n"
                f"ORDER BY {ord_t2}\n"
                "LIMIT ", Slot.NEXT, " OFFSET ", Slot.NEXT, ";",
            ),
        )

        uses_group_buckets = (
            self.dialect == Dialect.POSTGRES
            and len(self.view.joins) <= 1
            and bool(group_mv_cols)
            and self.view.base_table.lower() not in self._tier2_subquery_tables()
        )

        trigger_ddls: List[str] = []
        trig_names: List[str] = []
        fn_names: List[str] = []
        aux_ddls: List[str] = (
            self._pg_view_lock_ddls(with_group_buckets=uses_group_buckets)
            if self.dialect == Dialect.POSTGRES
            else []
        )
        aux_names: List[str] = [self._pg_view_lock_table()] if self.dialect == Dialect.POSTGRES else []
        pg_reconcile_ddl: Optional[str] = None
        pg_reconcile_fn: Optional[str] = None
        single_pg_bracket: Optional[PgStatementBracket] = None
        if self.dialect == Dialect.POSTGRES and len(self.view.referenced_tables) == 1 and uses_group_buckets:
            ref_t = self.view.referenced_tables[0]
            stg_cols = self._pg_stage_cols_for_table(ref_t)
            stg_tbl, stg_ddl, stg_idx, stg_idx_ddl = self._pg_join_stage_table_ddls(ref_t, stg_cols)
            aux_ddls = [aux_ddls[0], stg_ddl, *aux_ddls[1:]]
            aux_names.append(stg_tbl)
            index_ddls.append(stg_idx_ddl)
            index_names.append(stg_idx)

            src_cols_csv_t2 = ", ".join(f"__mv_src.{self._q(c)}" for c in target_cols)
            full_refresh_t2 = [
                f"DELETE FROM {mv_table};",
                f"INSERT INTO {mv_table} ({cols_csv})\n"
                f"    SELECT {src_cols_csv_t2} FROM (\n{source_query_sql}\n    ) AS __mv_src{pg_alias_list};",
            ]
            reconcile_body = self._pg_group_scoped_body_for_signed(
                ref_t,
                mv_table,
                cols_csv,
                src_cols_csv_t2,
                group_mv_cols,
                source_query_sql,
                self._can_push_down_group_filter_into_where(),
                full_refresh_t2,
                self._pg_staged_rows_select(stg_tbl),
                group_col_types=col_types_by_lower,
                uses_group_buckets=True,
            )
            pg_reconcile_fn = self._pg_reconcile_fn_name()
            pg_reconcile_ddl = self._pg_reconcile_fn_ddl(
                pg_reconcile_fn, self._pg_view_lock_table(), [stg_tbl], reconcile_body
            )
            single_pg_bracket = PgStatementBracket(
                lock_table=self._pg_view_lock_table(),
                source_bit=1,
                reconcile_fn=pg_reconcile_fn,
                stage_sqls=self._pg_stage_sqls_for_table(ref_t, stg_tbl, stg_cols),
                trunc_cleanup_sql=(
                    f"DELETE FROM {stg_tbl} "
                    f"WHERE __mv_tx = pg_catalog.txid_current() AND __mv_seq = __mv_blk.__mv_bseq;"
                ),
            )

        pg_is_pg = self.dialect == Dialect.POSTGRES
        for ref_idx, ref_table in enumerate(self.view.referenced_tables):
            src_bit: Optional[int] = None
            bracket_override: Optional[PgStatementBracket] = None
            if pg_is_pg:
                if single_pg_bracket is not None:
                    bracket_override = single_pg_bracket
                else:
                    src_bit = (1 << ref_idx) if ref_idx < 60 else ((1 << 60) | (1 << 61))
            t_ddls, t_ns, f_ns = self._build_tier2_triggers_for_table(
                view_name=view_name,
                mv_table=mv_table,
                base_t=ref_table,
                target_cols=target_cols,
                group_mv_cols=group_mv_cols,
                source_query_sql=source_query_sql,
                group_col_types=col_types_by_lower,
                uses_group_buckets=uses_group_buckets,
                pg_bracket_source_bit=src_bit,
                pg_bracket_override=bracket_override,
            )
            trigger_ddls.extend(t_ddls)
            trig_names.extend(t_ns)
            fn_names.extend(f_ns)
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

