"""Classification of aggregate calls the algebraic compiler does not decompose.

The algebraic (Tier 1) compiler understands a fixed set of aggregates
(``AggFunc``). Every other aggregate -- ``JSON_AGG``, ``percentile_cont``,
``mode()``, ``ANY_VALUE``, ``regr_*``, user-defined aggregates, ... -- can
still be maintained exactly by re-running the view's ORIGINAL query: either
restricted to the affected groups (group-scoped recompute) or in full (full
refresh). This module answers the two questions the planner needs for that
routing, from the SQL text alone:

* which calls in an expression are aggregate calls (built-in names that
  sqlglot does not model are listed explicitly; see ``known_aggregate_names``);
* whether a call's result depends on the order in which the group's rows are
  fed to it. A group-scoped recompute reads the group's rows through a
  different plan than the live view (an extra ``WHERE`` on the group key), so
  it is only exact for aggregates whose result is a function of the group's
  multiset of rows. Order-sensitive calls are exact under a group-scoped
  recompute only with an aggregate-level ``ORDER BY`` that is a total order
  (it covers the primary key of every base table); otherwise the planner uses
  the full refresh of the original query.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional, Sequence

import sqlglot.errors
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.schema import MappingSchema

# Built-in aggregates (PostgreSQL 15-18, MySQL 8.4/9.x, MariaDB 10.11+,
# SQLite 3.x) that sqlglot parses as ``Anonymous`` instead of an ``AggFunc``.
_SQL_JSON_AGGREGATE_NAMES = frozenset({"JSON_ARRAYAGG", "JSON_OBJECTAGG"})
_POSTGRES_ONLY_AGGREGATE_NAMES = frozenset({
    "ANY_VALUE", "ARRAY_AGG", "STRING_AGG",
    "JSON_AGG", "JSON_AGG_STRICT", "JSONB_AGG", "JSONB_AGG_STRICT",
    "JSON_OBJECT_AGG", "JSON_OBJECT_AGG_STRICT", "JSON_OBJECT_AGG_UNIQUE",
    "JSON_OBJECT_AGG_UNIQUE_STRICT", "JSONB_OBJECT_AGG", "JSONB_OBJECT_AGG_STRICT",
    "JSONB_OBJECT_AGG_UNIQUE", "JSONB_OBJECT_AGG_UNIQUE_STRICT", "XMLAGG",
    "RANGE_AGG", "RANGE_INTERSECT_AGG",
})
# Keyed by the sqlglot dialect name (``engines._sqlglot_dialect``).
_KNOWN_AGGREGATE_NAMES_BY_DIALECT: dict[str, frozenset[str]] = {
    # pg_aggregate in pg_catalog (PG 18); SQL/JSON spellings since PG 16.
    "postgres": _SQL_JSON_AGGREGATE_NAMES | _POSTGRES_ONLY_AGGREGATE_NAMES,
    # MySQL 8.0.24+ adds the spatial aggregate ST_COLLECT.
    "mysql": _SQL_JSON_AGGREGATE_NAMES | frozenset({"ST_COLLECT"}),
    "mariadb": _SQL_JSON_AGGREGATE_NAMES,
    "sqlite": frozenset({"JSONB_GROUP_ARRAY", "JSONB_GROUP_OBJECT"}),
}


def known_aggregate_names(dialect: str) -> frozenset[str]:
    """Anonymous built-in aggregate names of one engine.

    ``dialect`` is a sqlglot dialect name (``engines._sqlglot_dialect``). It is
    required: a name that is an aggregate on one engine (PostgreSQL
    ``RANGE_AGG``) can be an application-defined scalar on another (SQLite).
    An unknown dialect raises instead of silently borrowing another engine's
    list.
    """
    try:
        return _KNOWN_AGGREGATE_NAMES_BY_DIALECT[dialect.lower()]
    except KeyError:
        raise ValueError(f"no built-in aggregate name list for dialect {dialect!r}") from None

# Aggregate results that are a function of the group's multiset of rows
# (deterministic regardless of the input order). Anything not listed here,
# including user-defined aggregates, is treated as order-sensitive.
_ORDER_INSENSITIVE_CLASSES: tuple[type, ...] = (
    exp.Count,
    exp.Min,
    exp.Max,
    exp.Sum,  # float SUM/AVG/VAR are governed by the float policy (planner)
    exp.Avg,
    exp.Stddev,
    exp.StddevPop,
    exp.StddevSamp,
    exp.Variance,
    exp.VariancePop,
    exp.BitwiseAndAgg,
    exp.BitwiseOrAgg,
    exp.BitwiseXorAgg,
    exp.LogicalAnd,
    exp.LogicalOr,
    exp.RegrCount,
    exp.Grouping,
)
_ORDER_INSENSITIVE_NAMES = frozenset(
    {
        "COUNT", "MIN", "MAX", "SUM", "TOTAL", "AVG", "BIT_AND", "BIT_OR", "BIT_XOR",
        "BOOL_AND", "BOOL_OR", "EVERY", "REGR_COUNT", "RANGE_AGG", "RANGE_INTERSECT_AGG",
    }
)


def call_name(node: exp.Expr, dialect: str = "postgres") -> str:
    """Upper-case SQL name of an aggregate call node as ``dialect`` spells it
    (``WITHIN GROUP`` unwrapped)."""
    if isinstance(node, exp.WithinGroup):
        inner = node.this
        return call_name(inner, dialect) if isinstance(inner, exp.Expr) else "WITHIN GROUP"
    if isinstance(node, exp.Anonymous):
        return str(node.name).upper()
    rendered = node.sql(dialect=dialect)
    head = rendered.split("(", 1)[0].strip()
    return head.upper() if head else type(node).__name__.upper()


def is_sqlite_scalar_minmax_node(node: exp.Expr, dialect: str) -> bool:
    """True when ``node`` is a SQLite 2+-argument scalar ``min(...)``/``max(...)``
    parsed as an ``exp.Min``/``exp.Max`` ``AggFunc`` (e.g. ``min(DISTINCT a, b)``)
    or ``exp.Anonymous``."""
    if dialect != "sqlite":
        return False
    if isinstance(node, (exp.Min, exp.Max)):
        inner = node.this
        if isinstance(inner, exp.Distinct) and len(inner.expressions) >= 2:
            return True
        return inner is not None and len(node.expressions) >= 1
    if isinstance(node, exp.Anonymous):
        return str(node.name).upper() in ("MIN", "MAX") and len(node.expressions) >= 2
    return False


def is_aggregate_call(node: exp.Expr, extra_names: frozenset[str], dialect: str) -> bool:
    """Whether ``node`` is an aggregate call (not a window function)."""
    if isinstance(node.parent, exp.Window):
        return False
    if is_sqlite_scalar_minmax_node(node, dialect):
        return False
    if isinstance(node, exp.WithinGroup):
        return True
    if isinstance(node, exp.AggFunc):
        return not isinstance(node.parent, exp.WithinGroup)
    if isinstance(node, exp.Anonymous):
        name = str(node.name).upper()
        return name in known_aggregate_names(dialect) or name in extra_names
    return False


def aggregate_calls(root: exp.Expr, extra_names: frozenset[str], dialect: str) -> List[exp.Expr]:
    """Outermost aggregate calls in ``root``, excluding subqueries and windows."""
    found: List[exp.Expr] = []

    def _walk(node: exp.Expr) -> None:
        if isinstance(node, (exp.Subquery, exp.Select)) and node is not root:
            return
        if isinstance(node, exp.Window):
            return
        if is_aggregate_call(node, extra_names, dialect):
            found.append(node)
            return
        for child in node.iter_expressions():
            _walk(child)

    _walk(root)
    return found


def is_order_sensitive(call: exp.Expr) -> bool:
    """Whether the call's result can depend on the order of its input rows."""
    if isinstance(call, exp.WithinGroup):
        # Ordered-set (percentile_cont/disc, mode) and hypothetical-set
        # aggregates sort their input by the WITHIN GROUP key; the result is a
        # function of the sorted multiset. (Values that compare equal but differ
        # -- a nondeterministic collation -- are a documented limitation.)
        return False
    if isinstance(call, _ORDER_INSENSITIVE_CLASSES):
        return False
    if isinstance(call, exp.Anonymous) and str(call.name).upper() in _ORDER_INSENSITIVE_NAMES:
        return False
    return True


def _is_distinct_call(call: exp.Expr) -> bool:
    if call.args.get("distinct"):
        return True
    return call.find(exp.Distinct) is not None


def aggregate_order_keys(call: exp.Expr, dialect: str) -> Optional[List[exp.Expr]]:
    """The aggregate-level ``ORDER BY`` keys of ``call``, or None without one."""

    def _find(node: exp.Expr) -> Optional[exp.Order]:
        for child in node.iter_expressions():
            if isinstance(child, (exp.Subquery, exp.Select, exp.Window)):
                continue
            if isinstance(child, exp.Order):
                return child
            if is_aggregate_call(child, frozenset(), dialect):
                continue
            nested = _find(child)
            if nested is not None:
                return nested
        return None

    order = _find(call)
    if order is None:
        return None
    return [o.this if isinstance(o, exp.Ordered) else o for o in order.expressions]


def has_total_input_order(
    call: exp.Expr,
    covers_every_primary_key: Callable[[Sequence[exp.Expr], exp.Expr], bool],
    dialect: str,
) -> bool:
    """Whether an order-sensitive call is fed its rows in one total order.

    True when the call has an aggregate-level ``ORDER BY`` whose keys cover
    the primary key of every base table (``covers_every_primary_key``) and the
    call is not ``DISTINCT`` (a DISTINCT call orders the surviving duplicates
    by an arbitrary representative row).
    """
    if _is_distinct_call(call):
        return False
    keys = aggregate_order_keys(call, dialect)
    if not keys:
        return False
    return covers_every_primary_key(keys, call)


def iter_unordered_order_sensitive_calls(
    root: exp.Expr,
    covers_every_primary_key: Callable[[Sequence[exp.Expr], exp.Expr], bool],
    extra_names: frozenset[str],
    dialect: str,
) -> Iterator[exp.Expr]:
    """Order-sensitive aggregate calls in ``root`` without a total input order."""
    for call in aggregate_calls(root, extra_names, dialect):
        if is_order_sensitive(call) and not has_total_input_order(call, covers_every_primary_key, dialect):
            yield call


def has_grouping_sets(select: exp.Expr) -> bool:
    """Whether a SELECT groups by ROLLUP, CUBE or GROUPING SETS (any dialect)."""
    group = select.args.get("group") if isinstance(select, exp.Select) else None
    if not isinstance(group, exp.Group):
        return False
    if group.args.get("rollup") or group.args.get("cube") or group.args.get("grouping_sets") or group.args.get("totals"):
        return True
    return group.find(exp.Rollup, exp.Cube, exp.GroupingSets) is not None


@dataclass(frozen=True)
class BaseTableInfo:
    """What ``ungrouped_columns`` needs to know of a source table (names lower-cased)."""

    columns: frozenset[str]
    # Each tuple lists columns whose values identify one row (a PRIMARY KEY or a non-partial UNIQUE index whose
    # columns admit no NULL, or the keys of a grouped derived table); () when the table has none.
    row_identities: tuple[tuple[str, ...], ...] = ()
    # The INTEGER PRIMARY KEY column (a SQLite rowid alias), if any: an equality with it matches at most one
    # row per value, so an inner join on it follows a GROUP BY key (see _ungrouped_in_select).
    rowid_alias: Optional[str] = None


def ungrouped_columns(
    root: exp.Expr,
    extra_names: frozenset[str],
    dialect: str,
    base_table: Callable[[exp.Table], Optional[BaseTableInfo]],
    is_scalar_call: Callable[[exp.Anonymous], bool],
) -> List[exp.Column]:
    """Columns a grouped SELECT of ``root`` reads outside every aggregate call and every GROUP BY key
    expression (SQLite and MySQL without ONLY_FULL_GROUP_BY take such a column from an arbitrary row of the group).

    A SELECT is grouped when it has a GROUP BY, a HAVING, or an aggregate call. The select list, the HAVING
    and (with a LIMIT) the ORDER BY are checked, in every SELECT of ``root`` (arms, CTEs, derived tables,
    subqueries). Names are resolved by sqlglot's own ``qualify`` (columns get their source, GROUP BY ordinals and
    select aliases are expanded) over a copy of ``root`` whose columns map back to the returned ones. A column is
    covered when it is, or sits inside, a GROUP BY key expression or an aggregate call that aggregates this
    SELECT (an unmodelled function that ``is_scalar_call`` does not classify as scalar may be a user-defined
    aggregate), or belongs to a source one of whose ``row_identities`` is among the GROUP BY key columns (each
    group is one row of it), or is a reference to a select alias (the aliased expression is checked itself).
    Columns that cannot be mapped back to ``root`` are returned from the qualified copy.
    """
    work = root.copy()
    for index, col in enumerate(work.find_all(exp.Column)):
        col.meta["origin"] = index
    originals = list(root.find_all(exp.Column))
    if dialect == "sqlite":  # `main.t` names the same table as `t`
        for node in work.find_all(exp.Table, exp.Column):
            if node.args.get("db") is not None and node.args["db"].name.lower() == "main":
                node.set("db", None)
    infos = {
        t.name.lower(): info for t in work.find_all(exp.Table) if not t.args.get("db") and (info := base_table(t))
    }
    schema = MappingSchema({n: {c: "unknown" for c in i.columns} for n, i in infos.items()}, dialect=dialect)
    try:
        qualified = qualify(
            work, schema=schema, dialect=dialect, validate_qualify_columns=False, identify=False,
            quote_identifiers=False, expand_stars=False,
        )
        for ident in qualified.find_all(exp.Identifier):  # `"g"` and `g` are one column: compare them as such
            ident.set("quoted", False)
        scopes = [sc for sc in traverse_scope(qualified) if isinstance(sc.expression, exp.Select)]
    except sqlglot.errors.SqlglotError:
        return []
    by_select = {id(sc.expression): sc for sc in scopes}

    def source_info(source: object) -> Optional[BaseTableInfo]:
        if isinstance(source, exp.Table):
            return infos.get(source.name.lower()) if not source.args.get("db") else None
        return _grouped_source_info(source) if isinstance(source, Scope) else None

    found: List[exp.Column] = []
    for scope in scopes:
        if isinstance(scope.expression, exp.Select) and _is_grouped(scope.expression, extra_names, dialect):
            found.extend(_ungrouped_in_select(scope, by_select, source_info, extra_names, dialect, is_scalar_call))
    out: List[exp.Column] = []
    seen: set[int] = set()
    for col in found:
        origin = col.meta.get("origin")
        if origin is None:
            out.append(col)
        elif origin not in seen:
            seen.add(origin)
            out.append(originals[origin])
    return out


def _is_grouped(select: exp.Select, extra_names: frozenset[str], dialect: str) -> bool:
    if select.args.get("group") or select.args.get("having"):
        return True
    return any(aggregate_calls(item, extra_names, dialect) for item in select.expressions)


def _group_keys(select: exp.Select) -> List[tuple[exp.Expr, bool]]:
    """The GROUP BY key expressions of ``select`` (already qualified, ordinals expanded), each with whether it is wrapped in a
    COLLATE other than BINARY (a coarser collation merges values that differ, so such a key does not identify
    its column's rows; BINARY is the finest and changes nothing)."""
    group = select.args.get("group")
    keys: List[tuple[exp.Expr, bool]] = []
    for key in group.expressions if isinstance(group, exp.Group) else ():
        key = key.unnest()
        coarser = False
        while isinstance(key, (exp.Collate, exp.Pos)):  # GROUP BY x COLLATE NOCASE / +x
            coarser = coarser or (isinstance(key, exp.Collate) and key.expression.name.upper() != "BINARY")
            key = key.this.unnest()
        if isinstance(key, exp.Literal) and key.is_int and 1 <= int(key.name) <= len(select.expressions):
            key = select.expressions[int(key.name) - 1].unalias()  # an ordinal under COLLATE is not expanded
        keys.append((key, coarser))
    return keys


def _grouped_source_info(source: Scope) -> Optional[BaseTableInfo]:
    """A derived table or CTE that is a plain GROUP BY query projecting every key column has one row per
    key: its output columns named after the keys identify its rows."""
    select = source.expression
    if not isinstance(select, exp.Select) or has_grouping_sets(select) or select.args.get("distinct"):
        return None
    keys = _group_keys(select)
    if not keys or any(coarser or not isinstance(k, exp.Column) for k, coarser in keys):
        return None
    outputs = [(item.alias_or_name.lower(), item.unalias()) for item in select.expressions]
    names = [next((n for n, e in outputs if e == k), None) for k, _ in keys]
    if None in names:
        return None
    return BaseTableInfo(frozenset(n for n, _ in outputs), (tuple(n for n in names if n),))


def _ungrouped_in_select(
    scope: Scope,
    by_select: dict[int, Scope],
    source_info: Callable[[object], Optional[BaseTableInfo]],
    extra_names: frozenset[str],
    dialect: str,
    is_scalar_call: Callable[[exp.Anonymous], bool],
) -> List[exp.Column]:
    select = scope.expression
    assert isinstance(select, exp.Select)
    infos = {alias: source_info(src) for alias, src in scope.sources.items()}
    aliases = {e.alias.lower() for e in select.expressions if e.alias}
    keys = _group_keys(select)
    key_exprs = [k for k, _ in keys]
    key_columns = {(k.table, k.name) for k, coarser in keys if isinstance(k, exp.Column) and not coarser}
    # An equality `x = y` of an inner join makes y a key column when x is one, and of a LEFT join (y being the
    # joined table: it matches one row or none) also when x belongs to a determined source; y is an INTEGER PRIMARY KEY.
    equalities = _join_equalities(select)
    for key, _ in keys:  # an inner join's USING key `COALESCE(t.id, u.id)`: both columns hold the same value
        if isinstance(key, exp.Coalesce) and all(isinstance(c, exp.Column) for c in (key.this, *key.expressions)):
            if all(not j.side for j in select.args.get("joins") or ()):
                key_columns.update((c.table, c.name.lower()) for c in (key.this, *key.expressions) if isinstance(c, exp.Column))
    determined: set[str] = set()
    while True:
        determined = {
            alias for alias, info in infos.items()
            if info is not None and any(all((alias, c) in key_columns for c in ident) for ident in info.row_identities)
        }
        grown = False
        for left, right, joined in equalities:
            for mine, other in ((left, right), (right, left)):
                info = infos.get(mine[0])
                if (
                    mine not in key_columns and info is not None and info.rowid_alias == mine[1]
                    and (joined is None or joined == mine[0]) and other[0] != mine[0]
                    and (other in key_columns or (joined is not None and other[0] in determined))
                ):
                    key_columns.add(mine)
                    grown = True
        if not grown:
            break
    def binding_scope(col: exp.Column) -> Optional[Scope]:
        """The innermost enclosing SELECT that has the column's source (a correlated column binds outward)."""
        node = col.find_ancestor(exp.Select)
        while node is not None:
            sc = by_select.get(id(node))
            if sc is not None and (col.table in sc.sources if col.table else node is col.find_ancestor(exp.Select)):
                return sc
            node = node.find_ancestor(exp.Select)
        return None

    def binds_here(call: exp.Expr) -> bool:
        """Whether the aggregate ``call`` is an aggregate of this SELECT. One inside a subquery is the subquery's
        own unless every column it reads is an outer one (SQLite then aggregates over the outer query)."""
        inner = by_select.get(id(call.find_ancestor(exp.Select)))
        return inner is None or inner is scope or not any(c.table in inner.sources for c in call.find_all(exp.Column))

    def windowed(call: exp.Expr) -> bool:
        head = call.parent if isinstance(call.parent, exp.Filter) and call.parent.this is call else call
        return isinstance(head.parent, exp.Window) and head.arg_key == "this"

    def maintained_through_join(col: exp.Column) -> bool:
        """A key-determined column that is a whole select item is not kept up to date when another source joins
        in next to an aggregate (UPDATE of its table leaves the stored value: measured on the join shapes of the
        tests); inside an expression it is."""
        item = col.parent if isinstance(col.parent, exp.Alias) else col
        if item.parent is not select or len(scope.sources) < 2 or (col.table, col.name.lower()) in key_columns:
            return True
        aggregates = [
            call for part in (*select.expressions, select.args.get("having")) if part is not None
            for call in aggregate_calls(part, extra_names, dialect)
            if call.find_ancestor(exp.Select) is select and not windowed(call)
        ]
        return not aggregates

    def covered(col: exp.Column) -> bool:
        if col.table in determined:
            return maintained_through_join(col)
        if not col.table and col.name.lower() in aliases:
            return True
        node: Optional[exp.Expr] = col
        while node is not None and node is not select:
            if any(node == k for k in key_exprs):
                return True
            if is_aggregate_call(node, extra_names, dialect) and not windowed(node) and binds_here(node):
                return True
            if (  # an aggregate in a window's PARTITION BY / ORDER BY (is_aggregate_call takes it for a windowed call)
                isinstance(node.parent, exp.Window) and node.arg_key != "this" and isinstance(node, exp.AggFunc)
                and not is_sqlite_scalar_minmax_node(node, dialect) and binds_here(node)
            ):
                return True
            if isinstance(node, exp.Filter) and not isinstance(node.parent, exp.Window) and binds_here(node):
                return True  # AGG(...) FILTER (WHERE cond): cond is evaluated per input row of the aggregate
            if isinstance(node, exp.Anonymous) and not is_scalar_call(node):
                return True
            node = node.parent
        return False

    checked = ["expressions", "having"] + (["order"] if select.args.get("limit") else [])
    out: List[exp.Column] = []
    for col in select.find_all(exp.Column):
        if binding_scope(col) is not scope:
            continue
        top: exp.Expr = col
        while top.parent is not None and top.parent is not select:
            top = top.parent
        if top.parent is select and top.arg_key in checked and not covered(col):
            out.append(col)
    return out


def _join_equalities(select: exp.Select) -> List[tuple[tuple[str, str], tuple[str, str], Optional[str]]]:
    """``(source, column)`` pairs equated by the ON conjuncts of the INNER and LEFT joins of ``select`` (``qualify``
    rewrites USING into ON), each with the joined table's alias for a LEFT join (only it is determined by the
    other side) or None for an inner join."""
    out: List[tuple[tuple[str, str], tuple[str, str], Optional[str]]] = []
    for join in select.args.get("joins") or ():
        on = join.args.get("on")
        side = (join.side or "").upper()
        if side not in ("", "LEFT") or join.kind not in ("", "INNER", "OUTER", None) or on is None:
            continue
        for eq in on.flatten() if isinstance(on, exp.And) else [on]:
            eq = eq.unnest()
            if isinstance(eq, exp.EQ) and isinstance(eq.this, exp.Column) and isinstance(eq.expression, exp.Column):
                out.append((
                    (eq.this.table, eq.this.name.lower()), (eq.expression.table, eq.expression.name.lower()),
                    join.this.alias_or_name if side else None,
                ))
    return out
