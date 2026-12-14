"""Server-backed PostgreSQL GUC-dependent text/JSON/XML output check.

Runs inside ``matview.binding._postgres._bind_in_transaction`` on the binder's
owned connection with the registration session's settings, ``lock_timeout``,
``statement_timeout``, and ``BindFailure`` classification.

PostgreSQL formats several data types using session-level GUCs
(``extra_float_digits``, ``DateStyle``, ``IntervalStyle``, ``TimeZone``,
``bytea_output``, ``lc_monetary``, ``search_path``). Because a maintenance
trigger runs in the writer's session while readers may run in sessions with
different GUC settings, formatting such values as text, JSON, or XML freezes
the writer's formatting into the materialized view and diverges from the live
view.

This module:
1. Identifies AST nodes that format values as text, JSON, or XML (casts,
   ``||`` concatenation, text/XML functions, JSON serialization functions).
2. Probes the actual ``pg_type.oid`` of each formatting target and argument
   directly from the connected PostgreSQL server via a rolled-back
   ``SAVEPOINT`` + ``LIMIT 0`` query (``cur.description[i].type_code``).
   Non-SQL errors (timeouts, connection loss, privilege errors) are re-raised
   to the binder so they are reported as ``BindFailure.TIMEOUT`` /
   ``CONNECTION`` / ``PRIVILEGE`` rather than "type could not be determined".
3. Classifies every probed ``pg_type.oid`` recursively on the server
   (unwrapping domains, arrays, ranges, multiranges, and composite types to
   their leaf types) for both formatting targets (catching ``text[]``,
   ``varchar[]``, domains over ``text[]``, and composites with text/JSON
   fields) and formatted arguments (allowing enums, ``citext``, and a small
   allowlist of GUC-independent built-in types).
4. Fails closed (returns a refusal message) whenever the SQL cannot be parsed
   or a probed target/argument type is not provably GUC-independent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from . import BindFailure

# Leaf pg_catalog base types whose text/XML output is independent of all session GUCs
# (TimeZone, DateStyle, IntervalStyle, extra_float_digits, bytea_output, lc_monetary,
# search_path). Note: ``regtype`` is deliberately excluded because its text output
# depends on ``search_path``; ``timetz`` is included because its text representation
# carries its own offset independent of ``TimeZone``/``DateStyle``.
_PG_SAFE_TEXT_BASE_TYPES: FrozenSet[str] = frozenset({
    "bool",
    "int2",
    "int4",
    "int8",
    "numeric",
    "text",
    "varchar",
    "bpchar",
    "char",
    "name",
    "uuid",
    "oid",
    "xid",
    "xid8",
    "cid",
    "tid",
    "json",
    "jsonb",
    "bit",
    "varbit",
    "time",
    "timetz",
    "inet",
    "cidr",
    "macaddr",
    "macaddr8",
    "int2vector",
    "oidvector",
    "xml",
})

# In PostgreSQL JSON serialization (to_json/to_jsonb/json_agg/...), date and timestamp
# without time zone always format as ISO-8601 regardless of DateStyle; timestamptz,
# interval, float4/float8, bytea, money, geometric types, and reg* still depend on GUCs.
_PG_SAFE_JSON_BASE_TYPES: FrozenSet[str] = _PG_SAFE_TEXT_BASE_TYPES | frozenset({
    "date",
    "timestamp",
})

_PG_TEXT_TARGET_TYPES: FrozenSet[str] = frozenset({
    "text",
    "varchar",
    "bpchar",
    "char",
    "name",
    "xml",
})

_PG_JSON_TARGET_TYPES: FrozenSet[str] = frozenset({
    "json",
    "jsonb",
})

_TEXT_FORMAT_FUNCS: FrozenSet[str] = frozenset({
    "CONCAT",
    "CONCAT_WS",
    "CONCATWS",
    "FORMAT",
    "QUOTE_LITERAL",
    "QUOTE_NULLABLE",
    "QUOTE_IDENT",
    "TEXT",
    "BPCHAR",
    "VARCHAR",
    "CHAR",
    "NAME",
    "XML",
    "ARRAY_TO_STRING",
    "ARRAYTOSTRING",
    "STRING_AGG",
    "GROUP_CONCAT",
    "GROUPCONCAT",
    "XMLAGG",
    "XMLELEMENT",
    "XMLFOREST",
    "XMLCONCAT",
    "XMLATTRIBUTES",
    "XMLROOT",
    "XMLPI",
    "XMLCOMMENT",
})

_JSON_FORMAT_FUNCS: FrozenSet[str] = frozenset({
    "TO_JSON",
    "TO_JSONB",
    "JSON",
    "JSONB",
    "ARRAY_TO_JSON",
    "ROW_TO_JSON",
    "JSON_BUILD_OBJECT",
    "JSONB_BUILD_OBJECT",
    "JSON_BUILD_ARRAY",
    "JSONB_BUILD_ARRAY",
    "JSON_AGG",
    "JSONB_AGG",
    "JSONARRAYAGG",
    "JSON_OBJECT_AGG",
    "JSONB_OBJECT_AGG",
    "JSONOBJECTAGG",
    "JSONBOBJECTAGG",
    "JSON_OBJECT",
    "JSONB_OBJECT",
    "JSONOBJECT",
    "JSONARRAY",
})

_KEY_VALUE_TYPES: Tuple[type, ...] = tuple(
    cls
    for cls in (
        getattr(sqlglot_exp, "JSONKeyValue", None),
        getattr(sqlglot_exp, "KeyValue", None),
    )
    if isinstance(cls, type)
)


@dataclass(frozen=True)
class _FormatCheck:
    """One formatting site in the view AST to verify against PostgreSQL's pg_type."""

    node_sql: str
    enclosing_select: sqlglot_exp.Select
    in_where: bool
    kind: str  # "cast" | "dpipe" | "text_fn" | "json_fn"
    target_expr: Optional[sqlglot_exp.Expr]  # Cast / DPipe result node to check target type
    arg_exprs: Tuple[sqlglot_exp.Expr, ...]


def _func_names_upper(node: sqlglot_exp.Expr) -> Set[str]:
    if isinstance(node, sqlglot_exp.Anonymous):
        return {str(node.name).upper()}
    if isinstance(node, sqlglot_exp.Func):
        return {node.key.upper(), node.sql_name().upper()}
    return set()


def _unwrap_arg(expr: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    if isinstance(expr, sqlglot_exp.Paren) and expr.this is not None:
        return _unwrap_arg(expr.this)
    if isinstance(expr, sqlglot_exp.Order) and expr.this is not None:
        return _unwrap_arg(expr.this)
    if isinstance(expr, sqlglot_exp.Distinct):
        out: List[sqlglot_exp.Expr] = []
        for e in expr.expressions:
            out.extend(_unwrap_arg(e))
        return out
    if isinstance(expr, sqlglot_exp.Alias) and expr.this is not None:
        return _unwrap_arg(expr.this)
    if _KEY_VALUE_TYPES and isinstance(expr, _KEY_VALUE_TYPES):
        out = []
        if expr.this is not None and isinstance(expr.this, sqlglot_exp.Expr):
            out.extend(_unwrap_arg(expr.this))
        if expr.expression is not None and isinstance(expr.expression, sqlglot_exp.Expr):
            out.extend(_unwrap_arg(expr.expression))
        return out
    if isinstance(expr, sqlglot_exp.Tuple):
        out = []
        for e in expr.expressions:
            out.extend(_unwrap_arg(e))
        return out
    if isinstance(expr, sqlglot_exp.Anonymous) and str(expr.name).upper() in ("ROW", "XMLATTRIBUTES"):
        out = []
        for e in expr.expressions:
            out.extend(_unwrap_arg(e))
        return out
    return [expr]


def _func_args(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    raw: List[sqlglot_exp.Expr] = []
    if isinstance(node, sqlglot_exp.XMLElement):
        for e in node.expressions:
            if isinstance(e, sqlglot_exp.Expr):
                raw.append(e)
    elif isinstance(node, sqlglot_exp.Anonymous):
        raw.extend(node.expressions)
    else:
        if node.this is not None and isinstance(node.this, sqlglot_exp.Expr):
            raw.append(node.this)
        if node.expression is not None and isinstance(node.expression, sqlglot_exp.Expr):
            raw.append(node.expression)
        for e in node.args.get("expressions") or ():
            if isinstance(e, sqlglot_exp.Expr):
                raw.append(e)
    out: List[sqlglot_exp.Expr] = []
    for a in raw:
        out.extend(_unwrap_arg(a))
    return out


def _contains_aggregate(node: sqlglot_exp.Expr) -> bool:
    return next(node.find_all(sqlglot_exp.AggFunc, sqlglot_exp.WithinGroup), None) is not None


def _is_trivial_literal(expr: sqlglot_exp.Expr) -> bool:
    inner = expr.unnest()
    return isinstance(inner, (sqlglot_exp.Null, sqlglot_exp.Literal, sqlglot_exp.Boolean))


def _enclosing_select_and_where(node: sqlglot_exp.Expr) -> Tuple[Optional[sqlglot_exp.Select], bool]:
    in_where = False
    cur = node.parent
    while cur is not None:
        if isinstance(cur, sqlglot_exp.Where):
            in_where = True
        if isinstance(cur, sqlglot_exp.Select):
            return cur, in_where
        cur = cur.parent
    return None, False


def _collect_format_checks(root: sqlglot_exp.Expr) -> List[_FormatCheck]:
    """Collect every text/JSON/XML formatting site in ``root``."""
    checks: List[_FormatCheck] = []
    for node in root.walk():
        if isinstance(node, (sqlglot_exp.Cast, sqlglot_exp.TryCast)):
            if _is_trivial_literal(node.this):
                continue
            args = tuple(a for a in _unwrap_arg(node.this) if not _is_trivial_literal(a))
            if not args:
                continue
            sel, in_where = _enclosing_select_and_where(node)
            if sel is None:
                continue
            checks.append(
                _FormatCheck(
                    node_sql=node.sql(dialect="postgres"),
                    enclosing_select=sel,
                    in_where=in_where,
                    kind="cast",
                    target_expr=node,
                    arg_exprs=args,
                )
            )
            continue
        if isinstance(node, sqlglot_exp.DPipe):
            args = tuple(a for a in (node.this, node.expression) if a is not None and not _is_trivial_literal(a))
            if not args:
                continue
            sel, in_where = _enclosing_select_and_where(node)
            if sel is None:
                continue
            checks.append(
                _FormatCheck(
                    node_sql=node.sql(dialect="postgres"),
                    enclosing_select=sel,
                    in_where=in_where,
                    kind="dpipe",
                    target_expr=node,
                    arg_exprs=args,
                )
            )
            continue
        if isinstance(node, (sqlglot_exp.Func, sqlglot_exp.Anonymous)):
            fnames = _func_names_upper(node)
            if fnames & _TEXT_FORMAT_FUNCS:
                args = tuple(a for a in _func_args(node) if not _is_trivial_literal(a))
                if not args:
                    continue
                sel, in_where = _enclosing_select_and_where(node)
                if sel is None:
                    continue
                checks.append(
                    _FormatCheck(
                        node_sql=node.sql(dialect="postgres"),
                        enclosing_select=sel,
                        in_where=in_where,
                        kind="text_fn",
                        target_expr=None,
                        arg_exprs=args,
                    )
                )
            elif "TO_CHAR" in fnames:
                raw_args = _func_args(node)
                if len(raw_args) == 1 and not _is_trivial_literal(raw_args[0]):
                    sel, in_where = _enclosing_select_and_where(node)
                    if sel is not None:
                        checks.append(
                            _FormatCheck(
                                node_sql=node.sql(dialect="postgres"),
                                enclosing_select=sel,
                                in_where=in_where,
                                kind="text_fn",
                                target_expr=None,
                                arg_exprs=(raw_args[0],),
                            )
                        )
            elif fnames & _JSON_FORMAT_FUNCS:
                args = tuple(a for a in _func_args(node) if not _is_trivial_literal(a))
                if not args:
                    continue
                sel, in_where = _enclosing_select_and_where(node)
                if sel is None:
                    continue
                checks.append(
                    _FormatCheck(
                        node_sql=node.sql(dialect="postgres"),
                        enclosing_select=sel,
                        in_where=in_where,
                        kind="json_fn",
                        target_expr=None,
                        arg_exprs=args,
                    )
                )
    return checks


def _build_probe_sql(
    enclosing_select: sqlglot_exp.Select,
    keep_group: bool,
    exprs: Sequence[sqlglot_exp.Expr],
) -> str:
    """Build a ``SELECT <exprs> ... LIMIT 0`` query preserving the enclosing FROM/JOIN/CTE/LATERAL scope."""
    probe = sqlglot_exp.Select()
    probe.set(
        "expressions",
        [sqlglot_exp.alias_(e.copy(), f"__mv_p{i}") for i, e in enumerate(exprs)],
    )
    if enclosing_select.args.get("from_") is not None:
        probe.set("from_", enclosing_select.args["from_"].copy())
    if enclosing_select.args.get("joins"):
        probe.set("joins", [j.copy() for j in enclosing_select.args["joins"]])
    if keep_group:
        if enclosing_select.args.get("where") is not None:
            probe.set("where", enclosing_select.args["where"].copy())
        if enclosing_select.args.get("group") is not None:
            probe.set("group", enclosing_select.args["group"].copy())

    # If enclosing_select sits inside a LATERAL or correlated subquery of an outer Select,
    # wrap it in CROSS JOIN LATERAL on the outer Select's FROM and preceding JOINs so
    # correlated references (e.g. a.ar || a.v) resolve cleanly.
    ancestors: List[sqlglot_exp.Expr] = []
    cur: Optional[sqlglot_exp.Expr] = enclosing_select
    while cur is not None:
        ancestors.append(cur)
        cur = cur.parent

    lat_idx = 0
    for anc in ancestors[1:]:
        if isinstance(anc, (sqlglot_exp.CTE, sqlglot_exp.With)):
            break
        if isinstance(anc, sqlglot_exp.Select) and anc.args.get("from_") is not None:
            anc_from = anc.args["from_"]
            if enclosing_select in list(anc_from.walk()):
                continue
            lat_idx += 1
            lat_alias = f"__mv_lat_{lat_idx}"
            outer_probe = sqlglot_exp.Select()
            outer_probe.set(
                "expressions",
                [
                    sqlglot_exp.alias_(
                        sqlglot_exp.column(f"__mv_p{i}", table=lat_alias),
                        f"__mv_p{i}",
                    )
                    for i in range(len(exprs))
                ],
            )
            outer_probe.set("from_", anc_from.copy())
            outer_joins: List[sqlglot_exp.Join] = []
            for j in anc.args.get("joins") or ():
                if enclosing_select in list(j.walk()):
                    break
                outer_joins.append(j.copy())
            lat_sub = sqlglot_exp.Lateral(
                this=sqlglot_exp.Subquery(this=probe),
                alias=sqlglot_exp.TableAlias(this=sqlglot_exp.to_identifier(lat_alias)),
            )
            outer_joins.append(sqlglot_exp.Join(this=lat_sub, kind="CROSS"))
            outer_probe.set("joins", outer_joins)
            probe = outer_probe

    # Preserve any WITH CTEs visible to enclosing_select (from root and ancestor queries).
    ctes: List[sqlglot_exp.CTE] = []
    seen_cte_names: Set[str] = set()
    for anc in reversed(ancestors):
        with_node = anc.args.get("with_")
        if isinstance(with_node, sqlglot_exp.With):
            for cte in with_node.expressions:
                cname = cte.alias.lower()
                if cname and cname not in seen_cte_names:
                    # Do not include the CTE that directly contains enclosing_select or any later CTEs
                    # (a CTE in a WITH list can only reference earlier CTEs, never itself or later ones),
                    # EXCEPT for the recursive arm of a WITH RECURSIVE CTE, which references its own
                    # anchor arm's output column types.
                    if enclosing_select in list(cte.walk()):
                        if (
                            with_node.args.get("recursive")
                            and isinstance(cte.this, sqlglot_exp.Union)
                            and cte.this.this is not None
                            and cte.this.expression is not None
                            and enclosing_select in list(cte.this.expression.walk())
                        ):
                            anchor_cte = cte.copy()
                            anchor_cte.set("this", cte.this.this.copy())
                            seen_cte_names.add(cname)
                            ctes.append(anchor_cte)
                        break
                    seen_cte_names.add(cname)
                    ctes.append(cte.copy())
            if with_node.args.get("recursive"):
                probe.set("with_", sqlglot_exp.With(expressions=ctes, recursive=True))
    if ctes and probe.args.get("with_") is None:
        probe.set("with_", sqlglot_exp.With(expressions=ctes))
    probe = probe.limit(0)
    return probe.sql(dialect="postgres")


def _probe_group_oids(
    cur: Any,
    enclosing_select: sqlglot_exp.Select,
    keep_group: bool,
    exprs: Sequence[sqlglot_exp.Expr],
    classify_exc: Callable[[BaseException], BindFailure],
) -> List[Optional[int]]:
    """Run a rolled-back SAVEPOINT LIMIT 0 describe probe inside the binder's transaction."""

    def _run(sql: str) -> Optional[List[Optional[int]]]:
        cur.execute("SAVEPOINT __mv_guc_probe")
        try:
            cur.execute(sql)
            desc = cur.description or ()
            return [int(col.type_code) if col.type_code is not None else None for col in desc]
        except Exception as exc:
            reason = classify_exc(exc)
            if reason != BindFailure.REJECTED:
                # Propagate timeouts, connection errors, privilege errors, etc.
                # directly to the binder so they are classified accurately.
                raise
            return None
        finally:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT __mv_guc_probe")
                cur.execute("RELEASE SAVEPOINT __mv_guc_probe")
            except Exception:
                # If the connection broke, let the outer exception propagate.
                pass

    res = _run(_build_probe_sql(enclosing_select, keep_group, exprs))
    if res is not None and len(res) == len(exprs):
        return res

    # Fallback: probe each expression individually so one unprobeable expression
    # does not hide the types of sibling expressions in the same SELECT.
    out: List[Optional[int]] = []
    for expr in exprs:
        single = _run(_build_probe_sql(enclosing_select, keep_group, [expr]))
        out.append(single[0] if single is not None and len(single) == 1 else None)
    return out


_PG_TYPE_RECURSIVE_SQL = """
WITH RECURSIVE t(root_oid, oid, depth) AS (
    SELECT o, o, 0 FROM pg_catalog.unnest(%s::pg_catalog.oid[]) AS o
    UNION ALL
    SELECT t.root_oid, nxt.oid, t.depth + 1
    FROM t
    JOIN pg_catalog.pg_type pt ON pt.oid = t.oid
    CROSS JOIN LATERAL (
        SELECT pt.typbasetype AS oid WHERE pt.typtype = 'd' AND pt.typbasetype <> 0
        UNION ALL
        SELECT pt.typelem AS oid WHERE pt.typtype = 'b' AND pt.typlen = -1 AND pt.typelem <> 0
        UNION ALL
        SELECT r.rngsubtype AS oid FROM pg_catalog.pg_range r WHERE pt.typtype = 'r' AND r.rngtypid = pt.oid
        UNION ALL
        SELECT r.rngsubtype AS oid FROM pg_catalog.pg_range r WHERE pt.typtype = 'm' AND r.rngmultitypid = pt.oid
        UNION ALL
        SELECT a.atttypid AS oid FROM pg_catalog.pg_attribute a
        WHERE pt.typtype = 'c' AND a.attrelid = pt.typrelid AND a.attnum > 0 AND NOT a.attisdropped
    ) AS nxt
    WHERE t.depth < 16
)
SELECT DISTINCT t.root_oid, pt.typtype, pn.nspname, pt.typname, pt.typlen, pt.typelem
FROM t
JOIN pg_catalog.pg_type pt ON pt.oid = t.oid
JOIN pg_catalog.pg_namespace pn ON pn.oid = pt.typnamespace
"""


def _pg_typeof_inner_arg(node: sqlglot_exp.Expr) -> Optional[sqlglot_exp.Expr]:
    """If ``node`` is ``pg_typeof(arg)`` (or ``pg_catalog.pg_typeof(arg)``),
    return ``arg``; otherwise ``None``."""
    cur = node
    while isinstance(cur, sqlglot_exp.Paren) and cur.this is not None:
        cur = cur.this
    if (
        isinstance(cur, sqlglot_exp.Dot)
        and isinstance(cur.this, (sqlglot_exp.Identifier, sqlglot_exp.Column))
        and cur.this.name.lower() == "pg_catalog"
        and isinstance(cur.expression, sqlglot_exp.Expr)
    ):
        cur = cur.expression
    if isinstance(cur, sqlglot_exp.Func) and "PG_TYPEOF" in _func_names_upper(cur):
        args = _func_args(cur)
        if len(args) == 1:
            return args[0]
    return None


def _classify_pg_type_oids(
    cur: Any,
    oids: Set[int],
) -> Tuple[Dict[int, Tuple[bool, bool, str]], Dict[int, Optional[str]], Set[int]]:
    """Classify every OID in ``oids`` recursively using ``pg_catalog.pg_type``.

    Returns:
      - ``leaf_info[oid] = (safe_for_text, safe_for_json, description)``
      - ``target_kind[oid] = "text" | "json" | None`` (checking every leaf inside
        domains, arrays, ranges, multiranges, and composites so container casts
        such as ``text[]``, ``varchar[]``, domains over ``text[]``, and
        composites with text/JSON fields are all classified).
      - ``pg_catalog_root_oids``: root OIDs declared in ``pg_catalog`` (used to
        allow ``pg_typeof(builtin_col)::text`` while still refusing
        ``pg_typeof(user_type_col)::text`` and arbitrary ``regtype::text``).
    """
    if not oids:
        return {}, {}, set()
    oid_list = sorted(oids)
    cur.execute(_PG_TYPE_RECURSIVE_SQL, (oid_list,))
    leaves_by_root: Dict[int, List[Tuple[str, str, str]]] = {o: [] for o in oid_list}
    all_rows_by_root: Dict[int, Set[str]] = {o: set() for o in oid_list}
    for root_oid, typtype, nspname, typname, typlen, typelem in cur.fetchall():
        r_oid = int(root_oid)
        tt = str(typtype)
        ns = str(nspname)
        tn = str(typname)
        all_rows_by_root.setdefault(r_oid, set()).add(ns)
        is_container = (
            tt in ("d", "r", "m", "c")
            or (tt == "b" and int(typlen) == -1 and int(typelem) != 0)
        )
        if not is_container:
            leaves_by_root.setdefault(r_oid, []).append((tt, ns, tn))

    pg_catalog_root_oids = {
        o for o, nss in all_rows_by_root.items() if nss == {"pg_catalog"}
    }

    leaf_info: Dict[int, Tuple[bool, bool, str]] = {}
    target_kind: Dict[int, Optional[str]] = {}
    for o in oid_list:
        leaves = leaves_by_root.get(o, [])
        if not leaves:
            leaf_info[o] = (False, False, f"oid={o}")
            target_kind[o] = None
            continue
        safe_text = True
        safe_json = True
        bad_names: List[str] = []
        has_text_target = False
        has_json_target = False
        for tt, ns, tn in leaves:
            if tt == "b" and ((ns == "pg_catalog" and tn in _PG_TEXT_TARGET_TYPES) or tn == "citext"):
                has_text_target = True
            elif tt == "b" and ns == "pg_catalog" and tn in _PG_JSON_TARGET_TYPES:
                has_json_target = True
            if tt == "e":
                continue  # PostgreSQL enums are GUC-independent fixed labels
            is_citext = tt == "b" and tn == "citext"
            in_text = is_citext or (tt == "b" and ns == "pg_catalog" and tn in _PG_SAFE_TEXT_BASE_TYPES)
            in_json = is_citext or (tt == "b" and ns == "pg_catalog" and tn in _PG_SAFE_JSON_BASE_TYPES)
            if not in_text:
                safe_text = False
                bad_names.append(f"{ns}.{tn}" if ns != "pg_catalog" else tn)
            if not in_json:
                safe_json = False
        desc = ", ".join(sorted(set(bad_names))) if bad_names else "ok"
        leaf_info[o] = (safe_text, safe_json, desc)
        if has_text_target:
            target_kind[o] = "text"
        elif has_json_target:
            target_kind[o] = "json"
        else:
            target_kind[o] = None
    return leaf_info, target_kind, pg_catalog_root_oids


def check_guc_output_in_transaction(
    cur: Any,
    select_sql: str,
    classify_exc: Callable[[BaseException], BindFailure],
) -> Optional[str]:
    """Verify every text/JSON/XML formatting expression in ``select_sql`` against
    PostgreSQL's ``pg_type`` catalog inside the binder's active transaction.

    Returns ``None`` when all formatting expressions are provably GUC-independent,
    or a refusal message string when any formatting expression is GUC-dependent,
    unresolvable, or unparseable (fail-closed). Non-SQL server errors (timeouts,
    connection loss, privilege errors) propagate to the binder for ``BindFailure``
    classification.
    """
    try:
        root = sqlglot.parse_one(select_sql, read="postgres")
    except sqlglot.errors.SqlglotError as exc:
        return (
            f"could not parse SQL to verify GUC-independent text/JSON/XML output formatting "
            f"(fail-closed: {exc}). Rewrite the view into standard PostgreSQL syntax."
        )
    checks = _collect_format_checks(root)
    if not checks:
        return None

    # Group all probe expressions by (id(enclosing_select), keep_group).
    groups: Dict[Tuple[int, bool], Tuple[sqlglot_exp.Select, List[sqlglot_exp.Expr]]] = {}
    check_slots: List[Tuple[Optional[Tuple[Tuple[int, bool], int]], List[Tuple[Tuple[int, bool], int, sqlglot_exp.Expr]]]] = []
    for chk in checks:
        target_slot: Optional[Tuple[Tuple[int, bool], int]] = None
        if chk.target_expr is not None:
            t_keep = (not chk.in_where) and _contains_aggregate(chk.target_expr)
            t_key = (id(chk.enclosing_select), t_keep)
            if t_key not in groups:
                groups[t_key] = (chk.enclosing_select, [])
            t_idx = len(groups[t_key][1])
            groups[t_key][1].append(chk.target_expr)
            target_slot = (t_key, t_idx)
        arg_slots: List[Tuple[Tuple[int, bool], int, sqlglot_exp.Expr]] = []
        for a in chk.arg_exprs:
            a_keep = (not chk.in_where) and _contains_aggregate(a)
            a_key = (id(chk.enclosing_select), a_keep)
            if a_key not in groups:
                groups[a_key] = (chk.enclosing_select, [])
            a_idx = len(groups[a_key][1])
            groups[a_key][1].append(a)
            arg_slots.append((a_key, a_idx, a))
        check_slots.append((target_slot, arg_slots))

    group_oids: Dict[Tuple[int, bool], List[Optional[int]]] = {}
    all_oids: Set[int] = set()
    for key, (sel, expr_list) in groups.items():
        oids = _probe_group_oids(cur, sel, key[1], expr_list, classify_exc)
        group_oids[key] = oids
        for o in oids:
            if o is not None:
                all_oids.add(o)

    leaf_info, target_kind, _ = _classify_pg_type_oids(cur, all_oids)

    for chk, (target_slot, arg_slots) in zip(checks, check_slots):
        for_json = chk.kind == "json_fn"
        if chk.kind in ("cast", "dpipe"):
            assert target_slot is not None
            t_key, t_idx = target_slot
            t_oid = group_oids[t_key][t_idx]
            if t_oid is None:
                return (
                    f"formatting expression {chk.node_sql!r} has a PostgreSQL result type "
                    f"that could not be determined from the server (fail-closed against session "
                    f"GUC-dependent output formatting). Project the typed column directly or cast to an "
                    f"explicit GUC-independent type (for example, x::numeric::text or encode(b, 'hex'))."
                )
            tk = target_kind.get(t_oid)
            if tk is None:
                continue  # Not a text/XML/JSON formatting cast or concatenation
            if chk.kind == "dpipe" and tk != "text":
                continue
            for_json = tk == "json"

        for a_key, a_idx, arg_expr in arg_slots:
            a_oid = group_oids[a_key][a_idx]
            if a_oid is None:
                return (
                    f"formats an expression inside {chk.node_sql!r} whose PostgreSQL "
                    f"argument type could not be determined from the server (fail-closed against session "
                    f"GUC-dependent output formatting: extra_float_digits, DateStyle, IntervalStyle, "
                    f"TimeZone, bytea_output, lc_monetary, search_path). Project the typed column directly "
                    f"or convert explicitly (for example, x::numeric::text or encode(b, 'hex'))."
                )
            safe_text, safe_json, bad_desc = leaf_info.get(a_oid, (False, False, f"oid={a_oid}"))
            is_safe = safe_json if for_json else safe_text
            if not is_safe and bad_desc == "regtype":
                inner_arg = _pg_typeof_inner_arg(arg_expr)
                if inner_arg is not None:
                    i_keep = (not chk.in_where) and _contains_aggregate(inner_arg)
                    i_oids = _probe_group_oids(cur, chk.enclosing_select, i_keep, [inner_arg], classify_exc)
                    i_oid = i_oids[0] if i_oids else None
                    if i_oid is not None:
                        _, _, pg_cat_oids = _classify_pg_type_oids(cur, {i_oid})
                        if i_oid in pg_cat_oids:
                            is_safe = True
            if not is_safe:
                fmt_kind = "JSON" if for_json else "text/XML"
                return (
                    f"formats PostgreSQL type ({bad_desc}) as {fmt_kind} in "
                    f"{chk.node_sql!r}, whose output depends on session settings "
                    f"(extra_float_digits, DateStyle, IntervalStyle, TimeZone, bytea_output, "
                    f"lc_monetary, or search_path). Project the typed column directly or convert explicitly "
                    f"(for example, x::numeric::text or encode(b, 'hex'))."
                )
    return None
