"""One scope resolver for the floating-point full-refresh opt-in.

Under FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED (see planner._float_refresh_required) the view is
maintained by a full refresh of its ORIGINAL query, so the stored column types
must equal the types the engine gives the original query. They are derived
from declared base-table column types; that is only sound when every column
an aggregate (or window function) reads is PROVABLY a declared base-table
column of a known type. This module is the single place that decides it, for
every nesting level (top-level projection, windows, derived tables, CTEs,
LATERAL, scalar/correlated/EXISTS/IN subqueries, set operations) and every
join form (ON, USING, NATURAL):

* ``BASE``: the reference resolves, through its own scope chain, to exactly one
  declared base-table column (also through a derived table or CTE column that
  is a bare pass-through of such a column, and through a column that several
  USING/NATURAL sources define with the IDENTICAL type).
* ``CONFLICT``: the reference can denote columns of different declared types
  (a USING/NATURAL-merged column whose sources differ, an ambiguous column).
* ``UNKNOWN``: anything else (expression-valued derived/CTE column, recursive
  CTE, set operation, ``SELECT *``, table function, window result, unresolved
  name). The caller fails closed.

No type is ever guessed from an inner query's expressions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

from sqlglot import exp as sqlglot_exp

from .engines import Dialect, EngineSubdialect


def cte_ident_key(ident: Any, dialect: Optional[Dialect] = None) -> Optional[str]:
    """Canonical CTE/table lookup key for lexical CTE matching.

    PostgreSQL folds unquoted identifiers to lowercase while preserving case on
    double-quoted identifiers (``"U"`` != ``u``). Other dialects compare
    case-insensitively.
    """
    if isinstance(ident, sqlglot_exp.Identifier):
        name = ident.name
        if not name:
            return None
        if dialect == Dialect.POSTGRES and ident.quoted:
            return name
        return name.lower()
    if isinstance(ident, str) and ident:
        return ident.lower()
    return None


def cte_alias_key(cte: sqlglot_exp.Expr, dialect: Optional[Dialect] = None) -> Optional[str]:
    alias_node = cte.args.get("alias")
    if isinstance(alias_node, sqlglot_exp.TableAlias) and isinstance(alias_node.this, sqlglot_exp.Identifier):
        return cte_ident_key(alias_node.this, dialect)
    return cte_ident_key(cte.alias, dialect) if cte.alias else None


def cte_visible_members(
    with_node: sqlglot_exp.With,
    member_idx: int,
    dialect: Optional[Dialect] = None,
    subdialect: Optional[EngineSubdialect] = None,
) -> List[sqlglot_exp.Expr]:
    """Single source of truth for which CTE members of ``with_node`` are visible
    inside the body of ``with_node.expressions[member_idx]``.

    - SQLite exposes all siblings in any ``WITH`` list.
    - Under ``WITH RECURSIVE``, PostgreSQL and MariaDB expose all siblings
      (allowing forward references), while MySQL exposes only earlier siblings
      plus self (``members[: member_idx + 1]``).
    - Under non-recursive ``WITH``, PostgreSQL, MySQL, and MariaDB expose only
      strictly earlier siblings (``members[:member_idx]``).
    """
    members = list(with_node.expressions or ())
    is_rec = bool(with_node.args.get("recursive"))
    if dialect == Dialect.SQLITE:
        return members
    if is_rec:
        if dialect == Dialect.MYSQL and subdialect != EngineSubdialect.MARIADB:
            return members[: member_idx + 1]
        return members
    return members[:member_idx]


def resolve_visible_cte(
    src: sqlglot_exp.Table,
    dialect: Optional[Dialect] = None,
    subdialect: Optional[EngineSubdialect] = None,
) -> Optional[Tuple[sqlglot_exp.CTE, bool]]:
    """Return ``(cte_node, is_recursive)`` for the lexically visible CTE that
    ``src`` resolves to, or ``None`` if ``src`` is schema/catalog-qualified or
    resolves to a base table."""
    if src.args.get("db") or src.args.get("catalog"):
        return None
    tkey = cte_ident_key(src.this, dialect) or cte_ident_key(src.name, dialect)
    if not tkey:
        return None
    child: Any = src
    node = src.parent
    while node is not None:
        if isinstance(node, sqlglot_exp.With):
            is_rec = bool(node.args.get("recursive"))
            members = list(node.expressions)
            idx = next((i for i, m in enumerate(members) if m is child), len(members))
            visible = cte_visible_members(node, idx, dialect, subdialect)
            for m in visible:
                if isinstance(m, sqlglot_exp.CTE) and cte_alias_key(m, dialect) == tkey:
                    return m, is_rec
        else:
            w = node.args.get("with_") or node.args.get("with")
            if isinstance(w, sqlglot_exp.With) and child is not w:
                is_rec = bool(w.args.get("recursive"))
                for m in w.expressions:
                    if isinstance(m, sqlglot_exp.CTE) and cte_alias_key(m, dialect) == tkey:
                        return m, is_rec
        child, node = node, node.parent
    return None

from .logical_ir import ColumnDef

BASE = "base"
UNKNOWN = "unknown"
SELF = "self"  # a recursive CTE column that refers back to itself (neutral in its own type)
CONFLICT = "conflict"


@dataclass(frozen=True)
class Resolution:
    status: str
    column: Optional[ColumnDef] = None
    table: Optional[str] = None
    reason: str = ""
    # The defining expression of an expression-valued derived-table/CTE column
    # (UNKNOWN: its type is not derived here, but its leaf columns can be).
    expr: Any = None

    @property
    def ok(self) -> bool:
        return self.status == BASE


@dataclass
class FloatAuditNode:
    """One aggregate/window function of the query with the resolver's verdict."""

    site: Any  # the AST node: the call, or its Window
    fn_node: Any  # the call itself
    sql: str  # the call (with its OVER clause for a window)
    fn_sql: str  # the function call alone
    is_window: bool
    reaches: bool  # its value can flow into a stored column
    final: bool  # directly in the projection of the outermost SELECT / a top-level set-operation branch
    status: str  # BASE | UNKNOWN | CONFLICT for the argument columns
    per: List[Tuple[Any, Resolution]]
    reason: str
    order_sensitive: bool  # SUM/AVG/stat whose result depends on the row order
    in_derived: bool = False  # inside the body of a derived table, CTE or LATERAL
    derived_name: Optional[str] = None  # output column of the derived table/CTE holding the call
    compound_expr: Any = None  # the whole projection item when this call is part of a larger expression


def _in_window_spec(col: Any) -> bool:
    """Whether ``col`` sits in a window's PARTITION BY / ORDER BY / frame, not
    in the window function's own arguments."""
    child, up = col, col.parent
    while up is not None:
        if isinstance(up, sqlglot_exp.Window):
            return child is not up.this
        child, up = up, up.parent
    return False


def norm_type(data_type: str) -> str:
    """Upper-case a declared type name with runs of whitespace collapsed to one space."""
    out: List[str] = []
    for ch in data_type:
        if ch.isspace():
            if out and out[-1] != " ":
                out.append(" ")
        else:
            out.append(ch.upper())
    return "".join(out).rstrip(" ")


def is_unsigned_int_literal(text: str) -> bool:
    """True for a plain ASCII run of decimal digits (an integer literal's text)."""
    return text.isascii() and text.isdigit()


_FLOAT_DTYPES = frozenset({
    sqlglot_exp.DataType.Type.FLOAT, sqlglot_exp.DataType.Type.DOUBLE, sqlglot_exp.DataType.Type.UDOUBLE,
})
_INT_DTYPES = frozenset({
    sqlglot_exp.DataType.Type.TINYINT, sqlglot_exp.DataType.Type.SMALLINT, sqlglot_exp.DataType.Type.MEDIUMINT,
    sqlglot_exp.DataType.Type.INT, sqlglot_exp.DataType.Type.BIGINT, sqlglot_exp.DataType.Type.UTINYINT,
    sqlglot_exp.DataType.Type.USMALLINT, sqlglot_exp.DataType.Type.UMEDIUMINT, sqlglot_exp.DataType.Type.UINT,
    sqlglot_exp.DataType.Type.UBIGINT,
})


def parse_data_type(data_type: str, dialect: str) -> Optional[sqlglot_exp.DataType]:
    """The sqlglot AST of a declared column type, or None when it does not parse."""
    try:
        return sqlglot_exp.DataType.build(data_type, dialect=dialect)
    except Exception:  # noqa: BLE001 - any unparsable type is simply "not provable"
        return None


def numeric_type_family(data_type: str, dialect: str) -> Optional[str]:
    """'float' for a binary floating-point type, 'int' for an integer type
    (including MySQL display widths and UNSIGNED), None for anything else."""
    dt = parse_data_type(data_type, dialect)
    if dt is None:
        return None
    if dt.this in _FLOAT_DTYPES:
        return "float"
    if dt.this in _INT_DTYPES:
        return "int"
    return None


def decimal_scale_shape(data_type: str, dialect: str) -> str:
    """``DECIMAL/<scale>`` for an exact DECIMAL(p, s) type (precision ignored);
    the normalized type text otherwise."""
    t = norm_type(data_type)
    dt = parse_data_type(t, dialect)
    if dt is not None and dt.this == sqlglot_exp.DataType.Type.DECIMAL and len(dt.expressions) == 2:
        scale = dt.expressions[1]
        if isinstance(scale, sqlglot_exp.DataTypeParam) and isinstance(scale.this, sqlglot_exp.Literal):
            return f"DECIMAL/{scale.this.this}"
    return t


@dataclass
class _Source:
    names: List[str]
    kind: str  # "base" | "cte" | "derived" | "other"
    table: Optional[str] = None
    # Output column names when known (derived table / CTE / aliased function).
    cols: Optional[List[str]] = None
    body: Any = None  # the Select a pass-through column is resolved in
    branches: Optional[List[Any]] = None  # the Selects of a set-operation derived table
    header: Optional[List[str]] = None  # explicit column list of a CTE: name(a, b)
    cte_key: Optional[int] = None  # id of the CTE node (a recursive CTE refers to itself)
    recursive: bool = False


def _src_alias(node: Any) -> str:
    alias = node.args.get("alias") if hasattr(node, "args") else None
    return (getattr(alias, "name", "") or "").lower() if alias is not None else ""


class ScopeResolver:
    def __init__(
        self,
        root: Any,
        schemas_lower: Mapping[str, Any],
        common_type: Optional[Callable[[List[str], bool], Optional[str]]] = None,
        literal_type: Optional[Callable[[Any], str]] = None,
        expr_type: Optional[Callable[[Any], Optional[str]]] = None,
        dialect: Optional[Dialect] = None,
        subdialect: Optional[EngineSubdialect] = None,
    ) -> None:
        self.root = root
        self.schemas = schemas_lower
        self.dialect = dialect
        self.subdialect = subdialect
        # The engine's UNION result-type rule over declared column types
        # (None: a set-operation column is never provable).
        self.common_type = common_type
        self.literal_type = literal_type  # the engine type of a numeric literal
        # The provable type of a branch expression (None: not provable).
        self.expr_type = expr_type
        self._sources_cache: Dict[int, List[_Source]] = {}
        self._merged_cache: Dict[int, Set[str]] = {}
        self._active: Set[int] = set()
        self._rec_active: Set[Tuple[int, int]] = set()

    def _resolve_visible_cte(self, src: sqlglot_exp.Table, _tname: str) -> Optional[Tuple[Any, bool]]:
        return resolve_visible_cte(src, self.dialect, self.subdialect)

    # ---- scope construction -------------------------------------------------

    @staticmethod
    def _projection_names(select: Any) -> Optional[List[str]]:
        names: List[str] = []
        for proj in select.expressions:
            if isinstance(proj, sqlglot_exp.Star) or (
                isinstance(proj, sqlglot_exp.Column) and isinstance(proj.this, sqlglot_exp.Star)
            ):
                return None
            name = proj.alias_or_name
            if not name:
                return None
            names.append(name.lower())
        return names

    def _body_source(self, body: Any, names: List[str], kind: str) -> _Source:
        while isinstance(body, sqlglot_exp.Subquery):
            body = body.this
        if isinstance(body, sqlglot_exp.Select):
            return _Source(names=names, kind=kind, cols=self._projection_names(body), body=body)
        # A set operation: its column names are those of the first branch and
        # its types are the branches' common type. Provable only when every
        # branch projects a bare column at that position (see _setop_column).
        branches: List[Any] = []

        def flatten(n: Any) -> bool:
            if isinstance(n, sqlglot_exp.SetOperation):
                return flatten(n.this) and flatten(n.expression)
            while isinstance(n, sqlglot_exp.Subquery):
                n = n.this
            if isinstance(n, sqlglot_exp.Select):
                branches.append(n)
                return True
            if isinstance(n, sqlglot_exp.SetOperation):
                return flatten(n)
            return False

        ok = flatten(body)
        cols = self._projection_names(branches[0]) if ok and branches else None
        return _Source(names=names, kind=kind, cols=cols, body=None, branches=branches if ok else None)

    def _make_source(self, src: Any) -> Optional[_Source]:
        if isinstance(src, sqlglot_exp.Table):
            if not src.name:
                return None
            tname = src.name.lower()
            alias = (src.alias or "").lower()
            names = [alias] if alias else [tname]
            visible_cte = (
                self._resolve_visible_cte(src, tname)
                if not src.args.get("db") and not src.args.get("catalog")
                else None
            )
            if visible_cte is not None:
                cte, recursive = visible_cte
                tbl_alias = cte.args.get("alias")
                renamed = isinstance(tbl_alias, sqlglot_exp.TableAlias) and bool(tbl_alias.columns)
                made = self._body_source(cte.this, names, "cte")
                made.cte_key, made.recursive = id(cte), recursive
                if renamed:
                    made.header = [c.name.lower() for c in tbl_alias.columns]
                    made.cols = made.header
                return made
            if tname in self.schemas:
                return _Source(names=names, kind="base", table=tname)
            return _Source(names=names, kind="other")
        if isinstance(src, sqlglot_exp.Subquery):
            alias = _src_alias(src)
            return self._body_source(src.this, [alias] if alias else [], "derived")
        if isinstance(src, sqlglot_exp.Lateral) and isinstance(src.this, sqlglot_exp.Subquery):
            alias = _src_alias(src)
            return self._body_source(src.this.this, [alias] if alias else [], "derived")
        alias = _src_alias(src)
        return _Source(names=[alias] if alias else [], kind="other")

    def _sources(self, select: Any) -> List[_Source]:
        key = id(select)
        cached = self._sources_cache.get(key)
        if cached is not None:
            return cached
        out: List[_Source] = []
        from_clause = select.args.get("from_") or select.args.get("from")
        srcs: List[Any] = [getattr(from_clause, "this", None)] if from_clause is not None else []
        srcs += [getattr(j, "this", None) for j in (select.args.get("joins") or ())]
        for src in srcs:
            if src is None:
                continue
            made = self._make_source(src)
            if made is not None:
                out.append(made)
        self._sources_cache[key] = out
        return out

    # ---- resolution ---------------------------------------------------------

    def _base_column(self, table: str, name: str) -> Optional[ColumnDef]:
        ts = self.schemas.get(table)
        if ts is None:
            return None
        for c in ts.columns.values():
            if c.name.lower() == name:
                return c
        return None

    def _source_resolution(self, src: _Source, name: str, ref: Any) -> Resolution:
        if src.kind == "base":
            col = self._base_column(src.table or "", name)
            if col is None:
                return Resolution(UNKNOWN, reason=f"column {name} is not a declared column of {src.table}")
            return Resolution(BASE, col, src.table)
        if src.kind in ("derived", "cte") and src.branches:
            return self._setop_column(src, name)
        if src.kind in ("cte", "derived") and src.body is not None:
            return self._passthrough(src, name)
        if src.kind == "cte":
            return Resolution(UNKNOWN, reason=f"column {name} of a CTE whose body is not a SELECT or a set operation of SELECTs (recursive CTE)")
        if src.kind == "derived":
            return Resolution(UNKNOWN, reason=f"column {name} of a set-operation derived table")
        return Resolution(UNKNOWN, reason=f"column {name} of a table function or unsupported source")

    def _setop_column(self, src: _Source, name: str) -> Resolution:
        """Column of a UNION/UNION ALL/... derived table or CTE: BASE with the
        engine's common type when every branch projects a bare declared base
        column at that position, otherwise UNKNOWN."""
        if self.common_type is None or src.cols is None or name not in src.cols:
            return Resolution(UNKNOWN, reason=f"column {name} of a set-operation derived table")
        pos = src.cols.index(name)
        key = (src.cte_key, pos) if src.cte_key is not None else None
        if key is not None:
            if key in self._rec_active:
                return Resolution(SELF, reason=f"column {name} refers back to its own recursive CTE")
            self._rec_active.add(key)
        try:
            return self._setop_column_types(src, name, pos)
        finally:
            if key is not None:
                self._rec_active.discard(key)

    def _is_self_ref(self, e: Any) -> bool:
        return isinstance(e, sqlglot_exp.Column) and self.resolve(e).status == SELF

    def _setop_column_types(self, src: _Source, name: str, pos: int) -> Resolution:
        assert self.common_type is not None
        kind_txt = "a recursive CTE" if src.recursive else "a set-operation derived table"
        types: List[str] = []
        has_null = False
        for br in src.branches or []:
            if pos >= len(br.expressions):
                return Resolution(UNKNOWN, reason=f"column {name} of a set-operation derived table (arity)")
            proj = br.expressions[pos]
            inner = proj.this if isinstance(proj, sqlglot_exp.Alias) else proj
            while isinstance(inner, sqlglot_exp.Paren):
                inner = inner.this
            if isinstance(inner, sqlglot_exp.Null):
                has_null = True  # an untyped NULL takes the type of the other branches
                continue
            if isinstance(inner, sqlglot_exp.Literal) and not inner.args.get("is_string") and self.literal_type is not None:
                types.append(self.literal_type(inner))  # a numeric literal has its own engine type
                continue
            if (
                src.recursive
                and isinstance(inner, (sqlglot_exp.Add, sqlglot_exp.Sub))
                and isinstance(inner.expression, sqlglot_exp.Literal)
                and is_unsigned_int_literal(str(inner.expression.this))
                and self._is_self_ref(inner.this)
            ):
                # recursive step ``<this column of the previous level> +/- <integer literal>``:
                # keeps the integer type of the anchor term (checked natively)
                continue
            if not isinstance(inner, sqlglot_exp.Column) or isinstance(inner.this, sqlglot_exp.Star):
                et = self.expr_type(inner) if self.expr_type is not None else None
                if et:
                    types.append(et)
                    continue
                return Resolution(UNKNOWN, reason=f"column {name} of {kind_txt} is an expression in a branch")
            r = self.resolve(inner)
            if r.status == SELF:
                continue  # the recursive term passes the previous level's column through
            if not r.ok or r.column is None:
                return Resolution(UNKNOWN if r.status != CONFLICT else CONFLICT, reason=r.reason or f"a branch of column {name} is not a base column")
            types.append(r.column.data_type)
        common = self.common_type(types, has_null) if types else None
        if not common:
            return Resolution(UNKNOWN, reason=f"column {name} of a set-operation derived table has no provable common type")
        return Resolution(BASE, ColumnDef(name=name, data_type=common), None)

    def _passthrough(self, src: _Source, name: str) -> Resolution:
        body = src.body
        if src.header is not None:
            if name not in src.header or src.header.index(name) >= len(body.expressions):
                return Resolution(UNKNOWN, reason=f"column {name} is not in the CTE column list")
            matches = [body.expressions[src.header.index(name)]]
        else:
            matches = [p for p in body.expressions if (p.alias_or_name or "").lower() == name]
        if len(matches) != 1:
            return Resolution(UNKNOWN, reason=f"derived column {name} is ambiguous or not projected")
        proj = matches[0]
        inner = proj.this if isinstance(proj, sqlglot_exp.Alias) else proj
        while isinstance(inner, sqlglot_exp.Paren):
            inner = inner.this
        if not isinstance(inner, sqlglot_exp.Column) or isinstance(inner.this, sqlglot_exp.Star):
            return Resolution(
                UNKNOWN,
                reason=f"derived table or CTE column {name} is an expression ({inner.sql()[:60]}), not a base column",
                expr=inner,
            )
        if id(inner) in self._active:
            return Resolution(UNKNOWN, reason=f"derived column {name} is defined recursively")
        self._active.add(id(inner))
        try:
            return self.resolve(inner)
        finally:
            self._active.discard(id(inner))

    def resolve(self, col: Any) -> Resolution:
        name = (col.name or "").lower()
        qual = (col.table or "").lower()
        if isinstance(col.this, sqlglot_exp.Star) or not name:
            return Resolution(UNKNOWN, reason="star reference")
        node = col.parent
        while node is not None:
            if isinstance(node, sqlglot_exp.Select):
                sources = self._sources(node)
                if qual:
                    hits = [s for s in sources if qual in s.names]
                    if len(hits) == 1:
                        return self._source_resolution(hits[0], name, col)
                    if len(hits) > 1:
                        return Resolution(UNKNOWN, reason=f"alias {qual} is used by several sources")
                else:
                    owners: List[_Source] = []
                    for s in sources:
                        if s.kind == "base":
                            if self._base_column(s.table or "", name) is not None:
                                owners.append(s)
                        elif s.cols is None or name in s.cols:
                            owners.append(s)
                    if len(owners) == 1:
                        return self._source_resolution(owners[0], name, col)
                    if len(owners) > 1:
                        return self._merged(owners, name, col)
            node = node.parent
        return Resolution(UNKNOWN, reason=f"column {name} is not defined by any enclosing scope")

    def _merged(self, owners: List[_Source], name: str, col: Any) -> Resolution:
        """An unqualified column defined by several sources of one scope
        (USING / NATURAL merged column): its type is provable only when every
        source defines it with the identical declared type."""
        res = [self._source_resolution(s, name, col) for s in owners]
        if all(r.ok for r in res):
            types = {norm_type(r.column.data_type) for r in res if r.column is not None}
            if len(types) == 1:
                return res[0]
            return Resolution(
                CONFLICT,
                reason=(
                    f"column {name} is defined by several joined sources with different types "
                    f"({', '.join(sorted(types))}): a USING/NATURAL-merged column gets the engine's "
                    f"common type, which is not derived here"
                ),
            )
        return Resolution(UNKNOWN, reason=f"column {name} is defined by several sources of unknown type")

    def leaf_columns(self, expr: Any, depth: int = 0) -> Optional[List[ColumnDef]]:
        """The declared base columns an expression ultimately reads, looking
        through expression-valued derived-table/CTE columns; None when any
        column cannot be traced to a declared base column (unprovable)."""
        if depth > 8 or expr is None:
            return None
        out: List[ColumnDef] = []
        for col in expr.find_all(sqlglot_exp.Column):
            if _in_window_spec(col):
                continue  # PARTITION BY / ORDER BY columns feed no value
            r = self.resolve(col)
            if r.ok and r.column is not None:
                out.append(r.column)
            elif r.expr is not None:
                inner = self.leaf_columns(r.expr, depth + 1)
                if inner is None:
                    return None
                out += inner
            else:
                return None
        return out

    def resolve_expr(self, expr: Any) -> Tuple[str, List[Tuple[Any, Resolution]], str]:
        """Resolution of every column of ``expr``: (status, per-column list,
        reason). CONFLICT wins over UNKNOWN wins over BASE; an argument that
        contains a subquery is UNKNOWN."""
        if expr is None:
            return BASE, [], ""
        arg_node: Any = expr  # a sqlglot AST node, never SQL text
        if arg_node.find(sqlglot_exp.Select) is not None or arg_node.find(sqlglot_exp.Subquery) is not None:
            return UNKNOWN, [], "a subquery inside the aggregate argument"
        per: List[Tuple[Any, Resolution]] = []
        status, reason = BASE, ""
        for col in expr.find_all(sqlglot_exp.Column):
            r = self.resolve(col)
            per.append((col, r))
            if r.status == CONFLICT:
                status, reason = CONFLICT, r.reason
            elif r.status == UNKNOWN and status != CONFLICT:
                status, reason = UNKNOWN, r.reason
        return status, per, reason
