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

from .engines import Dialect, _sqlglot_dialect
from .logical_ir import ColumnDef
from .sql_type_text import parse_type_text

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


_INT_WIDTHS: Mapping[Any, int] = {
    sqlglot_exp.DataType.Type.TINYINT: 1, sqlglot_exp.DataType.Type.SMALLINT: 2,
    sqlglot_exp.DataType.Type.MEDIUMINT: 3, sqlglot_exp.DataType.Type.INT: 4,
    sqlglot_exp.DataType.Type.BIGINT: 8,
}


def integer_arithmetic_type(e: Any, declared_type: Callable[[Any], Optional[str]], dialect: Dialect) -> Optional[str]:
    """The type a set-operation column gets from a branch that adds, subtracts
    or multiplies signed integer base columns (``declared_type`` of a column
    node, None if unknown) and integer literals. PostgreSQL: the widest operand
    type (at least what holds each literal). MySQL/MariaDB: BIGINT, if an
    operand is a BIGINT or full-width INT column (MariaDB sizes the result by
    the operands' display widths and gives narrower arithmetic INT). None
    otherwise: unsigned operands (the result depends on sql_mode), division,
    other operand types, and other engines (SQLite integer arithmetic overflows
    into REAL)."""
    if dialect not in (Dialect.POSTGRES, Dialect.MYSQL):
        return None
    widths: List[int] = []
    columns = operators = 0
    wide = False  # a column wide enough for MariaDB to give BIGINT
    pending: List[Any] = [e]
    while pending:
        node = pending.pop()
        if isinstance(node, sqlglot_exp.Paren):
            pending.append(node.this)
        elif isinstance(node, (sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul)):
            pending += [node.this, node.expression]
            operators += 1
        elif isinstance(node, sqlglot_exp.Literal):
            text = str(node.this)
            if node.args.get("is_string") or not is_unsigned_int_literal(text) or int(text) >= 2**63:
                return None
            widths.append(4 if int(text) < 2**31 else 8)
        elif isinstance(node, sqlglot_exp.Column):
            data_type = declared_type(node)
            if data_type is None:
                return None
            declared = parse_type_text(data_type, dialect)
            if declared is None or len(declared.head_words) != 1 or declared.modifiers or declared.array_dims:
                return None  # UNSIGNED, ZEROFILL, int[]
            parsed = parse_data_type(norm_type(data_type), _sqlglot_dialect(dialect))
            width = _INT_WIDTHS.get(parsed.this) if parsed is not None else None
            if parsed is None or width is None:
                return None
            widths.append(width)
            columns += 1
            wide = wide or (width >= 4 and all(int(size.name) >= 11 for size in parsed.expressions))
        else:
            return None
    if not columns or not operators:  # "(a)" keeps the column's own type
        return None
    if dialect == Dialect.MYSQL:
        return "BIGINT" if wide else None
    return {2: "SMALLINT", 4: "INTEGER"}.get(max(widths), "BIGINT")


def reads_one_set_operation(root: Any, schemas_lower: Mapping[str, Any]) -> bool:
    """True when ``root`` is a SELECT whose only source is one non-recursive set
    operation (its sole CTE, named in FROM, or a derived table) of SELECTs that
    each read one base table, with no other SELECT anywhere: a column name then
    has exactly one possible meaning outside the branches."""
    if not isinstance(root, sqlglot_exp.Select) or root.args.get("joins"):
        return False
    source = getattr(root.args.get("from_") or root.args.get("from"), "this", None)
    with_node = root.args.get("with_") or root.args.get("with")
    cte_name = ""
    if with_node is None:
        if not isinstance(source, sqlglot_exp.Subquery):
            return False
        body: Any = source.this
    else:
        if with_node.args.get("recursive") or len(with_node.expressions) != 1:
            return False
        cte_name = with_node.expressions[0].alias.lower()
        if not isinstance(source, sqlglot_exp.Table) or source.args.get("db") or source.name.lower() != cte_name:
            return False
        body = with_node.expressions[0].this
    if not isinstance(body, sqlglot_exp.SetOperation):
        return False
    branches = 0
    pending: List[Any] = [body]
    while pending:
        node = pending.pop()
        if isinstance(node, sqlglot_exp.Subquery):
            pending.append(node.this)
        elif isinstance(node, sqlglot_exp.SetOperation):
            pending += [node.this, node.expression]
        else:
            if not isinstance(node, sqlglot_exp.Select) or node.args.get("joins"):
                return False
            table = getattr(node.args.get("from_") or node.args.get("from"), "this", None)
            if not isinstance(table, sqlglot_exp.Table):
                return False
            if table.name.lower() == cte_name or table.name.lower() not in schemas_lower:
                return False
            branches += 1
    return len(list(root.find_all(sqlglot_exp.Select))) == branches + 1


class ScopeResolver:
    def __init__(
        self,
        root: Any,
        schemas_lower: Mapping[str, Any],
        common_type: Optional[Callable[[List[str], bool], Optional[str]]] = None,
        literal_type: Optional[Callable[[Any], str]] = None,
        expr_type: Optional[Callable[[Any], Optional[str]]] = None,
        int_arithmetic: Optional[Dialect] = None,
    ) -> None:
        self.root = root
        self.schemas = schemas_lower
        # The engine's UNION result-type rule over declared column types
        # (None: a set-operation column is never provable).
        self.common_type = common_type
        self.literal_type = literal_type  # the engine type of a numeric literal
        # The provable type of a branch expression (None: not provable).
        self.expr_type = expr_type
        # Set (to the engine) only when reads_one_set_operation: a branch doing
        # integer arithmetic then counts, if the whole set-operation column is
        # an integer.
        self.int_arithmetic = int_arithmetic
        self._ctes: Dict[str, Tuple[Any, bool]] = {}
        for cte in root.find_all(sqlglot_exp.CTE):
            if cte.alias:
                with_node = cte.parent
                recursive = isinstance(with_node, sqlglot_exp.With) and bool(with_node.args.get("recursive"))
                self._ctes[cte.alias.lower()] = (cte, recursive)
        self._sources_cache: Dict[int, List[_Source]] = {}
        self._merged_cache: Dict[int, Set[str]] = {}
        self._active: Set[int] = set()
        self._rec_active: Set[Tuple[int, int]] = set()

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
            if not src.args.get("db") and tname in self._ctes:
                cte, recursive = self._ctes[tname]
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

    def _declared_type(self, column: Any) -> Optional[str]:
        """The declared type of a column reference that resolves to a base column."""
        res = self.resolve(column)
        return res.column.data_type if res.ok and res.column is not None else None

    def _setop_column_types(self, src: _Source, name: str, pos: int) -> Resolution:
        assert self.common_type is not None
        kind_txt = "a recursive CTE" if src.recursive else "a set-operation derived table"
        types: List[str] = []
        has_null = False
        int_arithmetic = False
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
                if not et and self.int_arithmetic is not None:
                    et = integer_arithmetic_type(inner, self._declared_type, self.int_arithmetic)
                    int_arithmetic = int_arithmetic or bool(et)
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
        if int_arithmetic and self.int_arithmetic is not None and not (
            common and numeric_type_family(norm_type(common), _sqlglot_dialect(self.int_arithmetic)) == "int"
        ):
            return Resolution(UNKNOWN, reason=f"column {name} of {kind_txt} is an expression in a branch")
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
