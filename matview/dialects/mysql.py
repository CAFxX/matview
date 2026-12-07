"""MySQL, MariaDB, and NewSQL-specific codegen helpers."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from .._host import MixinHost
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
from .templates import render_procedural_sql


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


    def _rewrite_mysql_not_in_subquery(self, sql: str) -> str:
        toks = sqlglot.tokenize(sql, read="mysql")
        n = len(toks)
        outer_tbl = ""
        for i, t in enumerate(toks):
            if t.token_type == SQLGlotTokenType.FROM and i + 1 < n:
                outer_tbl = toks[i + 1].text
                if i + 2 < n and toks[i + 2].token_type == SQLGlotTokenType.VAR and toks[i + 2].text.upper() != "WHERE":
                    outer_tbl = toks[i + 2].text
                break
        i = 0
        while i < n - 4:
            if (
                toks[i + 1].token_type == SQLGlotTokenType.NOT
                and toks[i + 2].token_type == SQLGlotTokenType.IN
                and toks[i + 3].token_type == SQLGlotTokenType.L_PAREN
                and toks[i + 4].token_type == SQLGlotTokenType.SELECT
            ):
                start_i = i
                if i >= 2 and toks[i - 1].token_type == SQLGlotTokenType.DOT:
                    start_i = i - 2
                    lhs = f"{toks[i - 2].text}.{toks[i].text}"
                else:
                    lhs = toks[i].text
                depth = 0
                rp_idx = -1
                for j in range(i + 3, n):
                    if toks[j].token_type == SQLGlotTokenType.L_PAREN:
                        depth += 1
                    elif toks[j].token_type == SQLGlotTokenType.R_PAREN:
                        depth -= 1
                        if depth == 0:
                            rp_idx = j
                            break
                if rp_idx != -1:
                    inner_sql = sql[toks[i + 3].end + 1 : toks[rp_idx].start].strip()
                    try:
                        sub_ast = parse_sql_ast(inner_sql, dialect=Dialect.MYSQL)
                    except sqlglot.errors.SqlglotError:
                        sub_ast = None
                    from_node = (
                        (sub_ast.args.get("from_") or sub_ast.args.get("from"))
                        if isinstance(sub_ast, sqlglot_exp.Select)
                        else None
                    )
                    if isinstance(sub_ast, sqlglot_exp.Select) and from_node:
                        in_from = from_node.this
                        in_tbl = in_from.name
                        in_alias = in_from.alias or "__mv_not_in"
                        rhs_col = sub_ast.expressions[0].name if sub_ast.expressions else "id"
                        w_node = sub_ast.args.get("where")
                        in_w = w_node.this.sql("mysql").strip() if w_node and w_node.this else ""
                        lhs_q = lhs if "." in lhs else f"{outer_tbl}.{lhs}"
                        rhs_q = f"{in_alias}.{rhs_col}"
                        w_empty = f" WHERE ({in_w})" if in_w else ""
                        w_corr = f" WHERE ({in_w}) AND ({rhs_q} IS NULL OR {rhs_q} = {lhs_q})" if in_w else f" WHERE ({rhs_q} IS NULL OR {rhs_q} = {lhs_q})"
                        replacement = (
                            f"(NOT EXISTS (SELECT 1 FROM {in_tbl} AS {in_alias}{w_empty}) "
                            f"OR ({lhs_q} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {in_tbl} AS {in_alias}{w_corr})))"
                        )
                        sql = sql[: toks[start_i].start] + replacement + sql[toks[rp_idx].end + 1 :]
                        toks = sqlglot.tokenize(sql, read="mysql")
                        n = len(toks)
                        i = 0
                        continue
            i += 1
        return sql

    def _enforce_mysql_no_session_timezone_exprs(self) -> None:
        """Refuse MySQL/MariaDB views containing TIMESTAMP conversions or
        session-``time_zone``-dependent calls (SEM-F6).

        In MySQL and MariaDB, ``TIMESTAMP`` columns store UTC instants, and any
        conversion to wall-clock date/time/calendar parts, strings, numbers,
        ``DATETIME``, or comparison against a ``DATETIME``/string literal uses
        ``@@SESSION.time_zone``. Similarly ``FROM_UNIXTIME(...)``,
        ``UNIX_TIMESTAMP(<non-TIMESTAMP>)``, and ``@@time_zone`` depend on
        ``@@SESSION.time_zone``. Freezing such expressions at write time diverges
        from the live view whenever writer and reader sessions use different time zones.
        """
        if self.dialect != Dialect.MYSQL:
            return
        raw_q = (self.raw_view.raw_select_sql or self.view.raw_select_sql or "").strip()
        if not raw_q:
            return
        try:
            q_ast = parse_sql_ast(raw_q, dialect=Dialect.MYSQL)
        except sqlglot.errors.SqlglotError as exc:
            raise UnsupportedMaterializedViewError(
                f"View {self.logical_view_name!r}: could not parse MySQL/MariaDB query "
                f"to verify session time_zone safety ({exc})."
            ) from exc

        _TS = "TIMESTAMP"
        _NULL = "NULL"
        _OTHER = "OTHER"

        def _is_ts_type(dt: Optional[str]) -> bool:
            up = (dt or "").strip().upper()
            return up == "TIMESTAMP" or up.startswith("TIMESTAMP(") or up.startswith("TIMESTAMP ")

        base_cols: Dict[str, List[Tuple[str, str]]] = {
            t_low: [(c.name.lower(), _TS if _is_ts_type(c.data_type) else _OTHER) for c in t_sc.columns.values()]
            for t_low, t_sc in self._schemas_lower.items()
        }

        def _refuse(node: Any, reason: str, remedy: str) -> None:
            snippet = node.sql(dialect="mysql") if isinstance(node, sqlglot_exp.Expr) else str(node)
            raise UnsupportedMaterializedViewError(
                f"View {self.logical_view_name!r}: MySQL/MariaDB expression {snippet!r} is "
                f"session-time_zone-dependent ({reason}) and cannot be frozen in a materialized view. "
                f"Remedy: {remedy}"
            )

        def _apply_col_aliases(
            cols: List[Tuple[str, str]], alias_node: Optional[sqlglot_exp.Expr]
        ) -> List[Tuple[str, str]]:
            if not isinstance(alias_node, sqlglot_exp.TableAlias):
                return cols
            explicit = [str(c.name).lower() for c in (alias_node.columns or ()) if getattr(c, "name", None)]
            if not explicit:
                return cols
            return [
                (explicit[idx] if idx < len(explicit) else name, kind)
                for idx, (name, kind) in enumerate(cols)
            ]

        def _lookup_col(
            col_node: sqlglot_exp.Column,
            scopes: List[Dict[str, Dict[str, str]]],
            select_aliases: Optional[Dict[str, str]] = None,
        ) -> str:
            c_low = (col_node.name or "").lower()
            if not c_low:
                return _OTHER
            t_low = (col_node.table or "").lower()
            if t_low:
                for sc in reversed(scopes):
                    if t_low in sc:
                        return sc[t_low].get(c_low, _OTHER)
                return _OTHER
            for sc in reversed(scopes):
                for cols in sc.values():
                    if c_low in cols:
                        return cols[c_low]
            if select_aliases is not None and c_low in select_aliases:
                return select_aliases[c_low]
            return _OTHER

        def _check_ts_compatible(node: sqlglot_exp.Expr, branch_types: Sequence[str], kind_desc: str) -> str:
            if _TS not in branch_types:
                return _NULL if (branch_types and all(bt == _NULL for bt in branch_types)) else _OTHER
            if any(bt not in (_TS, _NULL) for bt in branch_types):
                _refuse(
                    node,
                    f"{kind_desc} mixes TIMESTAMP with a non-TIMESTAMP value using session time_zone",
                    "compare epochs with UNIX_TIMESTAMP(ts) > N, extract UTC dates with "
                    "DATE(TIMESTAMP('1970-01-01') + INTERVAL UNIX_TIMESTAMP(ts) SECOND), "
                    "or project the raw TIMESTAMP column and convert in a reader query.",
                )
            return _TS

        def _row_types(
            expr: Optional[sqlglot_exp.Expr],
            scopes: List[Dict[str, Dict[str, str]]],
            ctes: Dict[str, List[Tuple[str, str]]],
            select_aliases: Optional[Dict[str, str]] = None,
        ) -> Optional[List[str]]:
            if expr is None:
                return None
            cur = expr
            while isinstance(cur, sqlglot_exp.Paren) and cur.this is not None:
                cur = cur.this
            if isinstance(cur, (sqlglot_exp.Any, sqlglot_exp.All)):
                cur = cur.this
            if isinstance(cur, sqlglot_exp.Tuple):
                return [_check_expr(e, scopes, ctes, select_aliases) for e in cur.expressions]
            if isinstance(cur, sqlglot_exp.Subquery):
                sub_cols = _walk_query(cur.this, scopes, ctes)
                return [k for _, k in sub_cols] if sub_cols else None
            if isinstance(cur, (sqlglot_exp.Select, sqlglot_exp.SetOperation)):
                sub_cols = _walk_query(cur, scopes, ctes)
                return [k for _, k in sub_cols] if sub_cols else None
            return None

        def _check_window_clause(
            win: sqlglot_exp.Window,
            scopes: List[Dict[str, Dict[str, str]]],
            ctes: Dict[str, List[Tuple[str, str]]],
            select_aliases: Optional[Dict[str, str]] = None,
        ) -> str:
            res = _check_expr(win.this, scopes, ctes, select_aliases) if win.this is not None else _OTHER
            for p in (win.args.get("partition_by") or ()):
                _check_expr(p, scopes, ctes, select_aliases)
            order_types: List[str] = []
            order_node = win.args.get("order")
            if isinstance(order_node, sqlglot_exp.Order):
                for o in order_node.expressions:
                    order_types.append(_check_expr(o, scopes, ctes, select_aliases))
            spec = win.args.get("spec")
            if isinstance(spec, sqlglot_exp.WindowSpec):
                for ch in spec.iter_expressions():
                    _check_expr(ch, scopes, ctes, select_aliases)
                if (str(spec.args.get("kind") or "").upper() == "RANGE") and (_TS in order_types):
                    for bound_key in ("start", "end"):
                        bv = spec.args.get(bound_key)
                        if isinstance(bv, sqlglot_exp.Interval) or (
                            isinstance(bv, sqlglot_exp.Expr) and bv.find(sqlglot_exp.Interval) is not None
                        ):
                            _refuse(
                                win,
                                "RANGE window frame with INTERVAL over TIMESTAMP depends on session time_zone",
                                "use ROWS frame, UNIX_TIMESTAMP(ts) RANGE frame, or evaluate the window in a reader query.",
                            )
            return res

        def _check_expr(
            node: Optional[sqlglot_exp.Expr],
            scopes: List[Dict[str, Dict[str, str]]],
            ctes: Dict[str, List[Tuple[str, str]]],
            select_aliases: Optional[Dict[str, str]] = None,
        ) -> str:
            if node is None:
                return _OTHER
            if isinstance(node, sqlglot_exp.Null):
                return _NULL
            if isinstance(node, sqlglot_exp.SessionParameter):
                pname = str(node.name or node.this or "").lower()
                if "time_zone" in pname:
                    _refuse(
                        node,
                        "referencing @@time_zone depends on the session time_zone",
                        "avoid @@time_zone in materialized views or evaluate the conversion in a reader query.",
                    )
                return _OTHER
            if isinstance(node, sqlglot_exp.Column):
                return _lookup_col(node, scopes, select_aliases)
            if isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Alias, sqlglot_exp.Ordered)):
                return _check_expr(node.this, scopes, ctes, select_aliases)
            if isinstance(node, (sqlglot_exp.Any, sqlglot_exp.All)):
                return _check_expr(node.this, scopes, ctes, select_aliases)
            if isinstance(node, sqlglot_exp.Distinct):
                ts_types = [_check_expr(e, scopes, ctes, select_aliases) for e in node.expressions]
                return ts_types[0] if len(ts_types) == 1 else _OTHER
            if isinstance(node, sqlglot_exp.Subquery):
                sub_cols = _walk_query(node.this, scopes, ctes)
                return sub_cols[0][1] if len(sub_cols) == 1 else _OTHER
            if isinstance(node, (sqlglot_exp.Select, sqlglot_exp.SetOperation)):
                sub_cols = _walk_query(node, scopes, ctes)
                return sub_cols[0][1] if len(sub_cols) == 1 else _OTHER
            if isinstance(node, sqlglot_exp.Is):
                _check_expr(node.this, scopes, ctes, select_aliases)
                _check_expr(node.expression, scopes, ctes, select_aliases)
                return _OTHER
            if isinstance(node, (sqlglot_exp.Not, sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Xor)):
                for ch in node.iter_expressions():
                    _check_expr(ch, scopes, ctes, select_aliases)
                return _OTHER
            if isinstance(node, sqlglot_exp.Exists):
                _walk_query(node.this, scopes, ctes)
                return _OTHER
            if isinstance(node, sqlglot_exp.Window):
                return _check_window_clause(node, scopes, ctes, select_aliases)

            # Unconditionally session-time_zone-dependent functions.
            if isinstance(node, sqlglot_exp.UnixToTime) or (
                isinstance(node, sqlglot_exp.Anonymous) and str(node.name or "").upper() == "FROM_UNIXTIME"
            ):
                _refuse(
                    node,
                    "FROM_UNIXTIME formats an epoch using session time_zone",
                    "store the integer epoch and apply FROM_UNIXTIME() in a reader query.",
                )
            if isinstance(node, (sqlglot_exp.TimeToUnix, sqlglot_exp.StrToUnix)) or (
                isinstance(node, sqlglot_exp.Anonymous) and str(node.name or "").upper() == "UNIX_TIMESTAMP"
            ):
                args: List[sqlglot_exp.Expr] = (
                    list(node.expressions)
                    if isinstance(node, sqlglot_exp.Anonymous)
                    else ([node.this] if node.this is not None else [])
                )
                if not args:
                    _refuse(
                        node,
                        "UNIX_TIMESTAMP() with no arguments depends on the current clock",
                        "pass a TIMESTAMP column explicitly (UNIX_TIMESTAMP(ts)) or evaluate in a reader query.",
                    )
                arg_t = _check_expr(args[0], scopes, ctes, select_aliases)
                if arg_t == _NULL:
                    return _NULL
                if arg_t != _TS:
                    _refuse(
                        node,
                        "UNIX_TIMESTAMP() on a non-TIMESTAMP value interprets it in session time_zone",
                        "pass a TIMESTAMP column (UNIX_TIMESTAMP(ts)) or apply UNIX_TIMESTAMP() in a reader query.",
                    )
                return _OTHER

            # Timezone-independent aggregates and window value functions on TIMESTAMP.
            if isinstance(node, sqlglot_exp.Count):
                for ch in node.iter_expressions():
                    _check_expr(ch, scopes, ctes, select_aliases)
                return _OTHER
            if isinstance(
                node,
                (
                    sqlglot_exp.Min,
                    sqlglot_exp.Max,
                    sqlglot_exp.AnyValue,
                    sqlglot_exp.FirstValue,
                    sqlglot_exp.LastValue,
                    sqlglot_exp.NthValue,
                ),
            ):
                arg_t = _check_expr(node.this, scopes, ctes, select_aliases)
                for k, v in node.args.items():
                    if k != "this" and isinstance(v, sqlglot_exp.Expr):
                        _check_expr(v, scopes, ctes, select_aliases)
                return _TS if arg_t == _TS else _OTHER
            if isinstance(node, (sqlglot_exp.Lag, sqlglot_exp.Lead)):
                arg_t = _check_expr(node.this, scopes, ctes, select_aliases)
                off_node = node.args.get("offset")
                if isinstance(off_node, sqlglot_exp.Expr):
                    _check_expr(off_node, scopes, ctes, select_aliases)
                def_node = node.args.get("default")
                if isinstance(def_node, sqlglot_exp.Expr):
                    def_t = _check_expr(def_node, scopes, ctes, select_aliases)
                    return _check_ts_compatible(node, [arg_t, def_t], type(node).__name__)
                return _TS if arg_t == _TS else _OTHER

            # Timezone-independent conditionals / value selectors (only if all non-NULL branches match).
            if isinstance(node, (sqlglot_exp.Coalesce, sqlglot_exp.Nullif, sqlglot_exp.Greatest, sqlglot_exp.Least)):
                vals: List[sqlglot_exp.Expr] = []
                if node.this is not None:
                    vals.append(node.this)
                if isinstance(node.expression, sqlglot_exp.Expr):
                    vals.append(node.expression)
                vals.extend(e for e in node.expressions if isinstance(e, sqlglot_exp.Expr))
                btypes = [_check_expr(v, scopes, ctes, select_aliases) for v in vals]
                return _check_ts_compatible(node, btypes, type(node).__name__)
            if isinstance(node, sqlglot_exp.If):
                _check_expr(node.this, scopes, ctes, select_aliases)
                t_true = _check_expr(node.args.get("true"), scopes, ctes, select_aliases)
                t_false = _check_expr(node.args.get("false"), scopes, ctes, select_aliases)
                return _check_ts_compatible(node, [t_true, t_false], "IF")
            if isinstance(node, sqlglot_exp.Case):
                subj_t = _check_expr(node.this, scopes, ctes, select_aliases) if node.this is not None else _OTHER
                btypes = []
                for when_node in (node.args.get("ifs") or ()):
                    cond_t = _check_expr(when_node.this, scopes, ctes, select_aliases)
                    if node.this is not None:
                        _check_ts_compatible(node, [subj_t, cond_t], "CASE comparison")
                    btypes.append(_check_expr(when_node.args.get("true"), scopes, ctes, select_aliases))
                if node.args.get("default") is not None:
                    btypes.append(_check_expr(node.args.get("default"), scopes, ctes, select_aliases))
                return _check_ts_compatible(node, btypes, "CASE")

            # Timezone-independent comparisons (scalar or multi-column row comparisons).
            if isinstance(
                node,
                (
                    sqlglot_exp.EQ,
                    sqlglot_exp.NEQ,
                    sqlglot_exp.NullSafeEQ,
                    sqlglot_exp.LT,
                    sqlglot_exp.LTE,
                    sqlglot_exp.GT,
                    sqlglot_exp.GTE,
                ),
            ):
                l_row = _row_types(node.this, scopes, ctes, select_aliases)
                r_row = _row_types(node.expression, scopes, ctes, select_aliases)
                if l_row is not None and r_row is not None and (len(l_row) > 1 or len(r_row) > 1):
                    for lt_i, rt_i in zip(l_row, r_row):
                        _check_ts_compatible(node, [lt_i, rt_i], "row comparison")
                    return _OTHER
                lt = l_row[0] if (l_row is not None and len(l_row) == 1) else _check_expr(node.this, scopes, ctes, select_aliases)
                rt = r_row[0] if (r_row is not None and len(r_row) == 1) else _check_expr(node.expression, scopes, ctes, select_aliases)
                _check_ts_compatible(node, [lt, rt], "comparison")
                return _OTHER
            if isinstance(node, sqlglot_exp.Between):
                bt = [
                    _check_expr(node.this, scopes, ctes, select_aliases),
                    _check_expr(node.args.get("low"), scopes, ctes, select_aliases),
                    _check_expr(node.args.get("high"), scopes, ctes, select_aliases),
                ]
                _check_ts_compatible(node, bt, "BETWEEN")
                return _OTHER
            if isinstance(node, sqlglot_exp.In):
                lhs_row = _row_types(node.this, scopes, ctes, select_aliases)
                q_sub = node.args.get("query")
                if lhs_row is not None and len(lhs_row) > 1:
                    if isinstance(q_sub, sqlglot_exp.Expr):
                        rhs_row = _row_types(q_sub, scopes, ctes, select_aliases)
                        if rhs_row is not None:
                            for lt_i, rt_i in zip(lhs_row, rhs_row):
                                _check_ts_compatible(node, [lt_i, rt_i], "row IN")
                    for elem in node.expressions:
                        elem_row = _row_types(elem, scopes, ctes, select_aliases)
                        if elem_row is not None:
                            for lt_i, rt_i in zip(lhs_row, elem_row):
                                _check_ts_compatible(node, [lt_i, rt_i], "row IN")
                    return _OTHER
                lhs_t = lhs_row[0] if (lhs_row is not None and len(lhs_row) == 1) else _check_expr(node.this, scopes, ctes, select_aliases)
                rhs_types: List[str] = []
                if isinstance(q_sub, sqlglot_exp.Expr):
                    sub_cols = _walk_query(q_sub.this if isinstance(q_sub, sqlglot_exp.Subquery) else q_sub, scopes, ctes)
                    rhs_types.append(sub_cols[0][1] if len(sub_cols) == 1 else _OTHER)
                for e in node.expressions:
                    rhs_types.append(_check_expr(e, scopes, ctes, select_aliases))
                _check_ts_compatible(node, [lhs_t, *rhs_types], "IN")
                return _OTHER

            # Fail closed: any other operator, cast, or function consuming a TIMESTAMP
            # value converts it using @@SESSION.time_zone.
            for ch in node.iter_expressions():
                if _check_expr(ch, scopes, ctes, select_aliases) == _TS:
                    _refuse(
                        node,
                        "converting or formatting a TIMESTAMP value depends on session time_zone",
                        "compare epochs with UNIX_TIMESTAMP(ts) > N, extract UTC dates with "
                        "DATE(TIMESTAMP('1970-01-01') + INTERVAL UNIX_TIMESTAMP(ts) SECOND), "
                        "or project the raw TIMESTAMP column and convert in a reader query.",
                    )
            return _OTHER

        def _check_join_using_or_natural(
            jn: sqlglot_exp.Join,
            prior_scope: Dict[str, Dict[str, str]],
            right_cols: List[Tuple[str, str]],
        ) -> None:
            right_map = dict(right_cols)
            using_cols = [str(u.name).lower() for u in (jn.args.get("using") or ()) if getattr(u, "name", None)]
            is_natural = str(jn.args.get("method") or "").upper() == "NATURAL" or bool(jn.args.get("natural"))
            if not using_cols and not is_natural:
                return
            check_names = using_cols if using_cols else list(right_map.keys())
            for cname in check_names:
                r_kind = right_map.get(cname)
                if r_kind is None:
                    continue
                for l_cols in prior_scope.values():
                    if cname in l_cols:
                        _check_ts_compatible(jn, [l_cols[cname], r_kind], f"JOIN column '{cname}'")

        def _collect_from_item(
            src_node: Optional[sqlglot_exp.Expr],
            outer_scopes: List[Dict[str, Dict[str, str]]],
            local_scope: Dict[str, Dict[str, str]],
            local_order: List[Tuple[str, List[Tuple[str, str]]]],
            ctes: Dict[str, List[Tuple[str, str]]],
            pending_ons: List[sqlglot_exp.Expr],
        ) -> List[Tuple[str, str]]:
            if src_node is None:
                return []
            if isinstance(src_node, sqlglot_exp.Lateral):
                # LATERAL sees left-side tables in local_scope as well as outer_scopes.
                lat_scopes = [*outer_scopes, local_scope]
                inner = src_node.this
                alias_node = src_node.args.get("alias") or (inner.args.get("alias") if isinstance(inner, sqlglot_exp.Expr) else None)
                cols = _walk_query(inner, lat_scopes, ctes)
                cols = _apply_col_aliases(cols, alias_node)
                a = ((alias_node.name if isinstance(alias_node, sqlglot_exp.TableAlias) else "") or "__lat").lower()
                local_scope[a] = dict(cols)
                local_order.append((a, cols))
                return cols
            if isinstance(src_node, sqlglot_exp.Table):
                t_low = (src_node.name or "").lower()
                alias_low = (src_node.alias or t_low).lower()
                if not src_node.db and t_low in ctes:
                    cols = list(ctes[t_low])
                elif t_low in base_cols:
                    cols = list(base_cols[t_low])
                else:
                    cols = []
                if alias_low:
                    local_scope[alias_low] = dict(cols)
                    local_order.append((alias_low, cols))
                nested_joins = src_node.args.get("joins") or ()
                all_cols = list(cols)
                for nj in nested_joins:
                    if isinstance(nj, sqlglot_exp.Join):
                        prior = dict(local_scope)
                        r_cols = _collect_from_item(nj.this, outer_scopes, local_scope, local_order, ctes, pending_ons)
                        _check_join_using_or_natural(nj, prior, r_cols)
                        if nj.args.get("on") is not None:
                            pending_ons.append(nj.args["on"])
                        all_cols.extend(r_cols)
                return all_cols
            if isinstance(src_node, sqlglot_exp.Subquery):
                inner = src_node.this
                # Parenthesized join `FROM (t JOIN u ON ...)` parses as Subquery(this=Table(t, joins=[...])).
                if isinstance(inner, (sqlglot_exp.Table, sqlglot_exp.Lateral)):
                    return _collect_from_item(inner, outer_scopes, local_scope, local_order, ctes, pending_ons)
                alias_node = src_node.args.get("alias")
                alias_low = (src_node.alias or "__sub").lower()
                cols = _walk_query(inner, outer_scopes, ctes)
                cols = _apply_col_aliases(cols, alias_node)
                local_scope[alias_low] = dict(cols)
                local_order.append((alias_low, cols))
                return cols
            return []

        def _walk_query(
            node: Optional[sqlglot_exp.Expr],
            outer_scopes: List[Dict[str, Dict[str, str]]],
            outer_ctes: Dict[str, List[Tuple[str, str]]],
        ) -> List[Tuple[str, str]]:
            if node is None:
                return []
            if isinstance(node, sqlglot_exp.Subquery):
                return _walk_query(node.this, outer_scopes, outer_ctes)
            ctes = dict(outer_ctes)
            with_node = node.args.get("with_") or node.args.get("with")
            if isinstance(with_node, sqlglot_exp.With):
                is_rec = bool(with_node.args.get("recursive"))
                for cte in with_node.expressions:
                    if not isinstance(cte, sqlglot_exp.CTE):
                        continue
                    cname = (cte.alias or "").lower()
                    alias_node = cte.args.get("alias")
                    if is_rec and cname and isinstance(cte.this, sqlglot_exp.SetOperation):
                        # Seed recursive CTE with its anchor arm column types before walking the recursive term.
                        seed_cols = _apply_col_aliases(_walk_query(cte.this.this, outer_scopes, ctes), alias_node)
                        ctes[cname] = seed_cols
                    cte_cols = _apply_col_aliases(_walk_query(cte.this, outer_scopes, ctes), alias_node)
                    if cname:
                        ctes[cname] = cte_cols
            if isinstance(node, sqlglot_exp.SetOperation):
                left_cols = _walk_query(node.this, outer_scopes, ctes)
                right_cols = _walk_query(node.expression, outer_scopes, ctes)
                merged: List[Tuple[str, str]] = []
                for idx, (l_name, l_kind) in enumerate(left_cols):
                    r_kind = right_cols[idx][1] if idx < len(right_cols) else _OTHER
                    m_kind = _check_ts_compatible(
                        node,
                        [l_kind, r_kind],
                        f"set operation column position {idx + 1}",
                    )
                    merged.append((l_name, m_kind))
                order_node = node.args.get("order")
                if isinstance(order_node, sqlglot_exp.Order):
                    merged_aliases = {cn: ck for cn, ck in merged if cn}
                    for o in order_node.expressions:
                        _check_expr(o, outer_scopes, ctes, merged_aliases)
                return merged
            if not isinstance(node, sqlglot_exp.Select):
                return []

            local_scope: Dict[str, Dict[str, str]] = {}
            local_order: List[Tuple[str, List[Tuple[str, str]]]] = []
            pending_ons: List[sqlglot_exp.Expr] = []
            from_node = node.args.get("from_") or node.args.get("from")
            if isinstance(from_node, sqlglot_exp.From) and from_node.this is not None:
                _collect_from_item(from_node.this, outer_scopes, local_scope, local_order, ctes, pending_ons)
            for jn in (node.args.get("joins") or ()):
                if isinstance(jn, sqlglot_exp.Join):
                    prior = dict(local_scope)
                    r_cols = _collect_from_item(jn.this, outer_scopes, local_scope, local_order, ctes, pending_ons)
                    _check_join_using_or_natural(jn, prior, r_cols)
                    if jn.args.get("on") is not None:
                        pending_ons.append(jn.args["on"])

            scopes = [*outer_scopes, local_scope]
            for on_expr in pending_ons:
                _check_expr(on_expr, scopes, ctes)

            where_node = node.args.get("where")
            if isinstance(where_node, sqlglot_exp.Where):
                _check_expr(where_node.this, scopes, ctes)

            out_cols: List[Tuple[str, str]] = []
            select_aliases: Dict[str, str] = {}
            for proj in node.expressions:
                if isinstance(proj, sqlglot_exp.Star):
                    for _, cols in local_order:
                        out_cols.extend(cols)
                        for cn, ck in cols:
                            select_aliases[cn] = ck
                    continue
                if isinstance(proj, sqlglot_exp.Column) and isinstance(proj.this, sqlglot_exp.Star):
                    t_low = (proj.table or "").lower()
                    for a, cols in local_order:
                        if a == t_low:
                            out_cols.extend(cols)
                            for cn, ck in cols:
                                select_aliases[cn] = ck
                    continue
                pt = _check_expr(proj, scopes, ctes)
                alias_name = (proj.alias or (proj.name if isinstance(proj, sqlglot_exp.Column) else "")).lower()
                out_cols.append((alias_name, pt))
                if alias_name:
                    select_aliases[alias_name] = pt

            for win_def in (node.args.get("windows") or ()):
                if isinstance(win_def, sqlglot_exp.Window):
                    _check_window_clause(win_def, scopes, ctes, select_aliases)

            group_node = node.args.get("group")
            if isinstance(group_node, sqlglot_exp.Group):
                for g in group_node.expressions:
                    _check_expr(g, scopes, ctes, select_aliases)
            having_node = node.args.get("having")
            if isinstance(having_node, sqlglot_exp.Having):
                _check_expr(having_node.this, scopes, ctes, select_aliases)
            order_node = node.args.get("order")
            if isinstance(order_node, sqlglot_exp.Order):
                for o in order_node.expressions:
                    _check_expr(o, scopes, ctes, select_aliases)
            return out_cols

        _walk_query(q_ast, [], {})
