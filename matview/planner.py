"""Compilation planning, strategy selection, limitation analysis, index validation, and diagnostics."""

from __future__ import annotations

from dataclasses import replace
import warnings
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
import sqlglot.tokens
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot import exp as sqlglot_exp

from .native_functions import set_returning_functions
from .nondeterminism import (
    Kind, NondeterministicUse, copies_timestamps_only, first_nondeterministic_use,
    session_settings_a_view_may_read,
    view_concatenates_rows,
    first_zone_dependent_timestamp_use,
)
from .name_binding import guard_mysql_temporary_tables, qualify_pg_query, relation_name, view_relations
from ._host import MixinHost
from .aggregate_semantics import is_sqlite_scalar_minmax_node
from .diagnostics import (
    MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT,
    NOTE_LEAD,
    SQLITE_APPLICATION_FUNCTION,
    SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT,
    SQLITE_STRICT_RECOMMENDED,
    Diagnostic,
    DiagnosticSeverity,
    Strategy,
    emit as emit_diagnostics,
    exact_fallback_message,
)
from .scope_resolver import (
    BASE,
    CONFLICT,
    UNKNOWN,
    FloatAuditNode,
    ScopeResolver,
    decimal_scale_shape,
    is_unsigned_int_literal,
    norm_type,
    numeric_type_family,
    parse_data_type,
)
from .engines import (
    AggFunc,
    ascii_fold,
    Dialect,
    EngineLimitationError,
    EngineLimitationWarning,
    EngineSubdialect,
    LimitationSeverity,
    MaintenanceStrategy,
    TransparencyLimitation,
    UnsupportedMaterializedViewError,
    _sqlglot_dialect,
    PER_CODE_OPT_IN_LIMITATIONS,
    SQLITE_DATA_DEPENDENT_CLOCK,
)
from .logical_ir import (
    MYSQL_PINNED_SESSION_SETTINGS,
    ColumnDef,
    JoinSpec,
    SessionPin,
    MaterializedViewPlan,
    union_session_pins,
    PlanDiagnostics,
    SelectItem,
    TableSchema,
    ViewSpec,
)
from .sql_type_text import parse_type_text, type_head_word
from .sql_frontend import (
    _set_operation_arm_tree,
    _sqlite_type_affinity,
    _FN_TO_AGG_ENUM,
    _STATISTICAL_ALIAS_NAMES,
    _contains_aggregate_call,
    _is_aggregate_call_node,
    _extract_cte_names_and_strip_with,
    _extract_set_op_branches_from_ast,
    _extract_verbatim_cte_or_subquery_sql,
    _has_subquery_ast,
    _spell_sqlite_in_relation,
    _is_pg_catalog_qualified,
    _is_simple_column_expr,
    _is_single_identifier_lexeme,
    _is_word_or_ident_token,
    _parse_index_col_ast,
    _parse_select_item,
    _parse_single_agg_expr,
    _parse_single_create_view_stmt,
    _sanitize_ident,
    _strip_outer_ident_quotes,
    _tokenize_sql,
    _unquote_ident,
    _unwrap_outer_parens,
    _unwrap_pg_catalog_agg_node,
    build_create_index_sql,
    parse_sql_ast,
    quote_sql_identifier,
)
from .sqlite_dialect import fold_written_types



# Diagnostic code of the HAVING scalar-subquery-aggregate fallback.
HAVING_SUBQUERY_AGGREGATE_FALLBACK = "HAVING_SUBQUERY_AGGREGATE_FALLBACK"
COLLATION_KEY_FALLBACK = "COLLATION_KEY_FALLBACK"
SQLITE_FK_CASCADE_JOIN_FULL_REFRESH = "SQLITE_FK_CASCADE_JOIN_FULL_REFRESH"

# SQLite FK referential actions (as recorded in TableSchema.fk_cascade_edges):
# the parent event that fires each one and the event it applies to the child
# rows. ON DELETE CASCADE deletes them; every other action updates them.
_SQLITE_FK_EVENTS = ("UPDATE", "DELETE")
_SQLITE_FK_ACTION_EFFECTS: Dict[str, Tuple[str, str]] = {
    "ON DELETE CASCADE": ("DELETE", "DELETE"),
    "ON DELETE SET NULL": ("DELETE", "UPDATE"),
    "ON DELETE SET DEFAULT": ("DELETE", "UPDATE"),
    "ON UPDATE CASCADE": ("UPDATE", "UPDATE"),
    "ON UPDATE SET NULL": ("UPDATE", "UPDATE"),
    "ON UPDATE SET DEFAULT": ("UPDATE", "UPDATE"),
}

# Diagnostic code of the full refresh of the original query (``atomic_query_sync``).
FULL_REFRESH_FALLBACK = "FULL_REFRESH_FALLBACK"

def _iter_agg_ast_nodes(root: sqlglot_exp.Expr, dialect: Dialect) -> List[sqlglot_exp.Expr]:
    """Return every aggregate call node in `root`, including PostgreSQL
    `pg_catalog.<agg>(...)` (with or without `FILTER`), while skipping
    non-`pg_catalog` schema-qualified UDFs (e.g. `myschema.sum(x)`)."""
    out: List[sqlglot_exp.Expr] = []
    seen: Set[int] = set()
    known_names = set(_FN_TO_AGG_ENUM) | set(_STATISTICAL_ALIAS_NAMES) | {"COUNT"}
    for n in root.walk():
        if isinstance(n, (sqlglot_exp.Dot, sqlglot_exp.Column)):
            unwrapped = _unwrap_pg_catalog_agg_node(n, dialect)
            if unwrapped is not None:
                fname = (
                    unwrapped.name.upper()
                    if isinstance(unwrapped, sqlglot_exp.Anonymous)
                    else unwrapped.sql_name().upper()
                )
                if isinstance(unwrapped, sqlglot_exp.AggFunc) or fname in known_names:
                    if id(unwrapped) not in seen:
                        seen.add(id(unwrapped))
                        out.append(n)
                    continue
        if isinstance(n, sqlglot_exp.AggFunc) and id(n) not in seen:
            if is_sqlite_scalar_minmax_node(n, _sqlglot_dialect(dialect)):
                continue
            parent = n.parent
            if isinstance(parent, sqlglot_exp.Dot) and parent.expression is n:
                if _unwrap_pg_catalog_agg_node(parent, dialect) is None:
                    continue
            seen.add(id(n))
            out.append(n)
    return out


def _projects_subquery(sql_text: str, dialect: Dialect) -> bool:
    """Whether the select-item expression `sql_text` contains a subquery.
    Fail-closed: text that does not parse counts as containing one."""
    try:
        node = parse_sql_ast(sql_text, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return True
    return any(sub is not node for sub in node.find_all(sqlglot_exp.Subquery, sqlglot_exp.Select))


_COLLATION_INVARIANT_COMPARISONS = (
    sqlglot_exp.EQ,
    sqlglot_exp.NEQ,
    sqlglot_exp.LT,
    sqlglot_exp.LTE,
    sqlglot_exp.GT,
    sqlglot_exp.GTE,
    sqlglot_exp.NullSafeEQ,
    sqlglot_exp.NullSafeNEQ,
)


def _is_collation_invariant_key_use(node: sqlglot_exp.Expr) -> bool:
    """True when ``node`` (a reference to a group key) is only compared with string literals or NULL, or tested for
    NULL: the key's own collation decides the comparison, so every spelling the collation merges (case, trailing
    spaces) gives the same answer. Anything else (``BINARY k``, ``LENGTH(k)``, ``k LIKE ...``, a comparison with
    another column or with an explicit ``COLLATE``) can tell the spellings apart."""
    parent = node.parent
    if isinstance(parent, sqlglot_exp.Is):
        return parent.this is node and isinstance(parent.expression, sqlglot_exp.Null)

    def constant(other: Optional[sqlglot_exp.Expr]) -> bool:
        return isinstance(other, sqlglot_exp.Null) or (isinstance(other, sqlglot_exp.Literal) and other.is_string)

    if isinstance(parent, _COLLATION_INVARIANT_COMPARISONS):
        return constant(parent.expression if parent.this is node else parent.this)
    if isinstance(parent, sqlglot_exp.In):
        return parent.this is node and not parent.args.get("query") and all(constant(e) for e in parent.expressions)
    if isinstance(parent, sqlglot_exp.Between):
        return parent.this is node and constant(parent.args.get("low")) and constant(parent.args.get("high"))
    return False


def _has_subquery_aggregate(sql_text: str, dialect: Dialect) -> bool:
    """Whether an aggregate appears inside a (scalar) subquery of `sql_text`:
    it belongs to that subquery, not to the view's groups."""
    try:
        node = parse_sql_ast(sql_text, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    for sub in node.find_all(sqlglot_exp.Subquery, sqlglot_exp.Select):
        if sub is node:
            continue
        if _iter_agg_ast_nodes(sub, dialect):
            return True
    return False


def _mixes_outer_and_subquery_aggregates(sql_text: str, dialect: Dialect) -> bool:
    """Whether `sql_text` combines an aggregate of the view's groups with an
    aggregate inside a scalar subquery (e.g. `SUM(x) + (SELECT MAX(v) FROM o)`)."""
    if not _has_subquery_aggregate(sql_text, dialect):
        return False
    try:
        node = parse_sql_ast(sql_text, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    for agg in _iter_agg_ast_nodes(node, dialect):
        parent = agg.parent
        while parent is not None and parent is not node and not isinstance(parent, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
            parent = parent.parent
        if parent is None or parent is node:
            return True
    return False


def _is_exact_numeric_type(data_type: str, sg_dialect: str) -> bool:
    """An integer or DECIMAL/NUMERIC type: an aggregate result the engine
    types so was accumulated exactly (a binary float argument, or a string
    read as one, gives a float result)."""
    family = numeric_type_family(norm_type(data_type), sg_dialect)
    if family is not None:
        return family == "int"
    dt = parse_data_type(norm_type(data_type), sg_dialect)
    return dt is not None and dt.this in (
        sqlglot_exp.DataType.Type.DECIMAL, sqlglot_exp.DataType.Type.UDECIMAL, sqlglot_exp.DataType.Type.BIGDECIMAL,
    )


def _columns_read_per_table(
    tree: sqlglot_exp.Expr, columns_of: Mapping[str, Set[str]]
) -> Tuple[Dict[str, Set[str]], Set[str]]:
    """What a view reads of each base table it names: ``({table: {lower-cased
    column names}}, {tables read through * or alias.*})``, tables lower-cased.
    ``columns_of`` maps a table to its lower-cased column names.

    Names resolve like SQL does, innermost SELECT first: a qualified column
    belongs to the table its qualifier names in the nearest SELECT that names
    it; an unqualified one to the tables of the nearest SELECT that have a
    column of that name. A qualifier that names a derived table or a CTE owns no
    base table (what it reads is read by the columns inside it), and
    ``COUNT(*)`` reads no column."""
    aliases: Dict[int, Dict[str, str]] = {}  # SELECT -> {alias or name: table}
    for node in tree.find_all(sqlglot_exp.Table):
        scope = node.find_ancestor(sqlglot_exp.Select)
        if scope is None:
            continue
        named = aliases.setdefault(id(scope), {})
        named[node.name.lower()] = node.name.lower()
        named[(node.alias_or_name or "").lower()] = node.name.lower()

    def scopes(node: sqlglot_exp.Expr) -> Iterator[Dict[str, str]]:
        select = node.find_ancestor(sqlglot_exp.Select)
        while select is not None:
            yield aliases.get(id(select), {})
            select = select.find_ancestor(sqlglot_exp.Select)

    def owners_of(qualifier: str, column: Optional[str], node: sqlglot_exp.Expr) -> Set[str]:
        for named in scopes(node):
            if qualifier:
                if qualifier in named:
                    return {named[qualifier]}
            else:
                found = {t for t in named.values() if column in columns_of.get(t, ())}
                if found:
                    return found
        return set()

    reads: Dict[str, Set[str]] = {}
    stars: Set[str] = set()
    for star in tree.find_all(sqlglot_exp.Star):
        parent = star.parent
        if isinstance(parent, sqlglot_exp.Column):  # alias.*
            stars |= owners_of(parent.table.lower(), None, star)
        elif isinstance(parent, sqlglot_exp.Select):  # SELECT *
            stars |= set(aliases.get(id(parent), {}).values())
    for col in tree.find_all(sqlglot_exp.Column):
        if isinstance(col.this, sqlglot_exp.Star):
            continue
        for owner in owners_of(col.table.lower(), col.name.lower(), col):
            reads.setdefault(owner, set()).add(col.name.lower())
    return reads, stars


def _unwrap_group_expr(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
    """``(g + w)`` and ``g + w COLLATE NOCASE`` group by what ``g + w`` groups by."""
    while isinstance(node, (sqlglot_exp.Collate, sqlglot_exp.Paren)):
        node = node.this
    return node


def _same_expr_modulo_qualifiers(a: sqlglot_exp.Expr, b: sqlglot_exp.Expr) -> bool:
    """Whether ``a`` and ``b`` are the same expression, a column qualifier counting
    only when both spellings of that column have one (``ik.s + ik.s`` is the group
    expression ``s + s``: an unqualified column of a valid view is unambiguous)."""
    if a == b:
        return True
    ca, cb = list(a.find_all(sqlglot_exp.Column)), list(b.find_all(sqlglot_exp.Column))
    if len(ca) != len(cb) or not ca:
        return False
    if any(x.table and y.table and x.table.lower() != y.table.lower() for x, y in zip(ca, cb)):
        return False
    bare_a, bare_b = a.copy(), b.copy()
    for tree in (bare_a, bare_b):
        for col in tree.find_all(sqlglot_exp.Column):
            col.set("table", None)
    return bare_a == bare_b


def _same_group_expr(a: sqlglot_exp.Expr, b: sqlglot_exp.Expr) -> bool:
    """Whether a select item IS a GROUP BY expression, as a DISTINCT over the
    grouped rows sees it: columns match by name (and by qualifier when both have
    one), parentheses do not matter, a collation does. ``s COLLATE NOCASE`` is
    not the key ``s``: DISTINCT compares it under NOCASE while the groups differ
    by case, so it can merge rows of different groups."""
    while isinstance(a, sqlglot_exp.Paren):
        a = a.this
    while isinstance(b, sqlglot_exp.Paren):
        b = b.this
    if isinstance(a, sqlglot_exp.Column) and isinstance(b, sqlglot_exp.Column):
        return a.name.lower() == b.name.lower() and (not a.table or not b.table or a.table.lower() == b.table.lower())
    return a == b


def _column_refs(node: sqlglot_exp.Expr) -> Set[Tuple[str, str]]:
    """The ``(qualifier, name)`` pairs, lower-cased, of every column ``node`` reads."""
    return {(c.table.lower(), c.name.lower()) for c in node.find_all(sqlglot_exp.Column)}

class PlannerMixin(MixinHost):
    """Planner methods for view unwrapping, decomposition, validation, strategy selection, and indexing."""

    def _detect_limitations(self) -> List[TransparencyLimitation]:
        lims: List[TransparencyLimitation] = []
        ref_tables = list(self.view.referenced_tables)
        # The original text: a derived table's unused column is dropped from the maintained view, not from the live one.
        use = next(
            (
                found
                for sql in dict.fromkeys((self.raw_view.raw_select_sql, self.view.raw_select_sql))
                if (found := first_nondeterministic_use(sql, self.dialect, self._schemas_lower, self.engine_version)) is not None
            ),
            None,
        )
        if use is None and self.raw_view.nondeterministic_calls:
            text, name = self.raw_view.nondeterministic_calls[0]
            use = NondeterministicUse(text, name, Kind.NON_DETERMINISTIC_FUNCTION)
        if use is not None:
            lims.append(self._nondeterminism_limitation(use))
        if self.dialect == Dialect.MYSQL and ref_tables:
            # Every MySQL/MariaDB registration states this limitation, so the
            # engine's other unguardable hole is announced with it.
            undetected = (
                f" Also, {self.engine_version.label} cannot show a trigger the writer's temporary tables: a TEMPORARY "
                f"table named like a source or matview table silently replaces it in the maintenance triggers "
                f"(MariaDB 11.2 and later fail such a write; until then, do not grant CREATE TEMPORARY TABLES "
                f"to writers)."
                if self._mariadb_cannot_see_temporary_tables()
                else ""
            )
            lims.append(
                TransparencyLimitation(
                    code="MYSQL_NO_TRUNCATE_TRIGGER",
                    severity=LimitationSeverity.WARNING,
                    dialect=Dialect.MYSQL,
                    affected_object=", ".join(ref_tables),
                    description=(
                        f"MySQL treats TRUNCATE TABLE on base table(s) ({', '.join(ref_tables)}) as a DDL "
                        f"operation that bypasses AFTER DELETE triggers, and MySQL does not support AFTER TRUNCATE triggers."
                        f"{undetected}"
                    ),
                    mitigation="Use DELETE FROM <table>; instead of TRUNCATE TABLE, or run within manager.bulk_changes().",
                )
            )
            for t_name in ref_tables:
                ts = self._schemas_lower.get(t_name.lower())
                if ts and ts.fk_cascade_actions:
                    lims.append(
                        TransparencyLimitation(
                            code="MYSQL_FK_CASCADE_NO_TRIGGER",
                            severity=LimitationSeverity.BLOCKER,
                            dialect=Dialect.MYSQL,
                            affected_object=ts.name,
                            description=(
                                f"Base table '{ts.name}' defines foreign-key cascading action(s) "
                                f"({', '.join(ts.fk_cascade_actions)}), which do not activate AFTER DELETE "
                                f"or AFTER UPDATE triggers in MySQL InnoDB."
                            ),
                            mitigation="Perform cascading deletes/updates explicitly in application SQL or use PostgreSQL/SQLite.",
                        )
                    )
        if self.dialect == Dialect.POSTGRES and not self.engine_version.supports_pg_statement_maintenance:
            lims.append(
                TransparencyLimitation(
                    code="POSTGRES_VERSION_NO_STATEMENT_TRIGGERS",
                    severity=LimitationSeverity.BLOCKER,
                    dialect=Dialect.POSTGRES,
                    affected_object=self.logical_view_name,
                    description=(
                        "PostgreSQL maintenance uses statement-level triggers with transition tables "
                        f"created with EXECUTE FUNCTION, which require PostgreSQL >= 11 (target engine is "
                        f"{self.engine_version.label})."
                    ),
                    mitigation="Upgrade PostgreSQL to 11 or later.",
                )
            )
        if self.view.has_window_func:
            if self.dialect == Dialect.SQLITE and not self.engine_version.supports_sqlite_window_functions:
                lims.append(
                    TransparencyLimitation(
                        code="SQLITE_VERSION_NO_WINDOW_FUNC",
                        severity=LimitationSeverity.BLOCKER,
                        dialect=Dialect.SQLITE,
                        affected_object=self.logical_view_name,
                        description=(
                            f"View '{self.logical_view_name}' uses window functions, which require "
                            f"SQLite >= 3.25.0 (target engine is {self.engine_version.label})."
                        ),
                        mitigation="Upgrade SQLite to >= 3.25.0 or rewrite the query without OVER (...).",
                    )
                )
            elif self.dialect == Dialect.MYSQL and not self.engine_version.supports_mysql_window_functions:
                lims.append(
                    TransparencyLimitation(
                        code="MYSQL_VERSION_NO_WINDOW_FUNC",
                        severity=LimitationSeverity.BLOCKER,
                        dialect=Dialect.MYSQL,
                        affected_object=self.logical_view_name,
                        description=(
                            f"View '{self.logical_view_name}' uses window functions, which require "
                            f"MySQL >= 8.0.0 or MariaDB >= 10.2.0 (target engine is {self.engine_version.label})."
                        ),
                        mitigation="Upgrade MySQL to >= 8.0.0 / MariaDB to >= 10.2.0 or rewrite the query.",
                    )
                )
        return lims

    def _nondeterminism_limitation(self, use: NondeterministicUse) -> TransparencyLimitation:
        mitigation = use.mitigation
        if self.dialect == Dialect.SQLITE and use.kind is Kind.CLOCK:
            mitigation += ' A column called "now" must be qualified: SQLite may read the bare quoted word as the clock.'
        data_dependent = use.kind is Kind.DATA_DEPENDENT_CLOCK
        return TransparencyLimitation(
            code=SQLITE_DATA_DEPENDENT_CLOCK if data_dependent else "NONDETERMINISTIC_EXPR",
            severity=LimitationSeverity.BLOCKER,
            dialect=self.dialect,
            affected_object=self.logical_view_name,
            description=(
                f"View query contains '{use.text}', which depends on {use.kind.value}"
                + (
                    " (the data decides: a value the view feeds it may be a clock keyword, which the live "
                    "view reads at the time of each read)"
                    if data_dependent
                    else ", so it cannot be maintained deterministically by incremental triggers"
                )
                + "."
            ),
            mitigation=mitigation,
        )

    def _timestamp_zone_limitations(
        self, strategy: Optional[MaintenanceStrategy], reported: Iterable[TransparencyLimitation]
    ) -> List[TransparencyLimitation]:
        """A MySQL/MariaDB TIMESTAMP converted to the writer's time zone when the view is maintained."""
        if self.dialect != Dialect.MYSQL or any(lim.code == "NONDETERMINISTIC_EXPR" for lim in reported):
            return []
        use = first_zone_dependent_timestamp_use(
            self.view.raw_select_sql, self._schemas_lower, self.engine_version,
            aggregates_read_later=strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and self._decomposed_ok,
        )
        return [] if use is None else [self._nondeterminism_limitation(use)]

    def _mysql_utc_maintenance(self) -> bool:
        """MySQL/MariaDB: whether this view's maintenance runs in UTC, which copies every TIMESTAMP unchanged
        across a DST fold. Only for a view that gives the same rows in every zone; any other is maintained in
        the writer's zone, which is what a reader in that zone computes."""
        return (
            self.dialect == Dialect.MYSQL
            and not any(lim.code == "NONDETERMINISTIC_EXPR" for lim in self.limitations)
            and self._mysql_handles_timestamps()
            and copies_timestamps_only(self.view.raw_select_sql, self._schemas_lower)
        )

    def _mysql_trigger_session_pins(self) -> List[SessionPin]:
        """MySQL/MariaDB: the session variables the row triggers' statements run under, set from the
        registering session (see ``MYSQL_PINNED_SESSION_SETTINGS``); empty offline. Only the settings the view
        may read: a pin doubles a simple trigger, and the server keeps every trigger of a table in memory."""
        if not self.view.session_pins:
            return []
        readable = session_settings_a_view_may_read(
            self.view.raw_select_sql, self._schemas_lower, mariadb=not self.engine_version.is_mysql
        )
        return [
            SessionPin(name, str(value), MYSQL_PINNED_SESSION_SETTINGS[name])
            for name, value in self.view.session_pins
            if name in readable
        ]

    def _mysql_group_concat_cut_message(self) -> Optional[str]:
        """MySQL/MariaDB: what a writer reads when a concatenation (GROUP_CONCAT, JSON_ARRAYAGG) in the maintenance
        of this view exceeds the length it was registered under (at most 128 characters: MySQL's MESSAGE_TEXT
        limit). None unless the view has one and its triggers run under a strict ``sql_mode``: under another the
        cut is a warning, which stores the cut text a read of the view in that mode returns as well."""
        if not self.view.strict_dml or not any(
            pin.name == "group_concat_max_len" for pin in self._mysql_trigger_session_pins()
        ):
            return None
        if not view_concatenates_rows(self.view.raw_select_sql):
            return None
        return (
            "matview: a GROUP_CONCAT or JSON_ARRAYAGG result exceeds the registered group_concat_max_len; "
            "re-register with a larger one"
        )

    def _order_sensitive_aggregate_limitations(
        self, strategy: MaintenanceStrategy, alg_mode: str
    ) -> List[TransparencyLimitation]:
        return (
            self._order_sensitive_shape_limitations(strategy, alg_mode)
            + self._mysql_group_index_limitations(strategy, alg_mode)
        )

    def _legacy_window_order_sensitive_exprs(self) -> List[str]:
        """Legacy (unscoped) classification of window SUM/AVG/VAR/STDDEV over arguments that are not provably
        exact (their running value also accumulates in plan order)."""
        if not self.view.has_window_func:
            return []
        try:
            root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return ["<window aggregate>"]
        names = {"SUM", "AVG", "VARIANCE", "VARIANCE_POP", "VAR_POP", "VAR_SAMP", "STDDEV",
                 "STDDEV_POP", "STDDEV_SAMP", "STD"}
        out: List[str] = []
        sg = _sqlglot_dialect(self.dialect)
        for w in root.find_all(sqlglot_exp.Window):
            fn = w.this
            # (SUM(x) FILTER (WHERE ...) OVER (...) is classified by the
            # scope-resolver audit, _float_audit_nodes, which unwraps FILTER.)
            if fn is not None:
                unwrapped_pg = _unwrap_pg_catalog_agg_node(fn, self.dialect)
                if unwrapped_pg is not None:
                    fn = unwrapped_pg
            if not isinstance(fn, sqlglot_exp.Func):
                continue
            fname = (
                fn.name.upper()
                if isinstance(fn, sqlglot_exp.Anonymous)
                else fn.sql_name().upper()
            )
            if fname not in names and str(getattr(fn, "name", "")).upper() not in names:
                continue
            arg = fn.this
            if isinstance(arg, sqlglot_exp.Distinct):
                arg = arg.expressions[0] if arg.expressions else None
            elif isinstance(fn, sqlglot_exp.Anonymous) and getattr(fn, "expressions", None):
                arg = fn.expressions[0]
            if arg is None:
                arg_sql = ""
            elif isinstance(arg, str):
                arg_sql = arg
            else:
                arg_sql = arg.sql(dialect=sg)
            if self._exact_numeric_precision_scale(arg_sql) is None or fname not in ("SUM", "AVG"):
                out.append(w.sql(dialect=sg))
        return out

    FLOAT_RELAXED_CODE = "FLOAT_REASSOCIATION_ALLOWED"
    FLOAT_REFRESH_CODE = "FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED"

    # PostgreSQL two-argument statistics: computed in float8 whatever the
    # argument type, accumulated in plan order like SUM/VAR.
    _PG_FLOAT8_STAT_FN_NAMES = frozenset({
        "CORR", "COVAR_POP", "COVAR_SAMP", "REGR_AVGX", "REGR_AVGY", "REGR_COUNT", "REGR_INTERCEPT",
        "REGR_R2", "REGR_SLOPE", "REGR_SXX", "REGR_SXY", "REGR_SYY",
    }) - {"REGR_COUNT"}
    _ORDER_SENSITIVE_FN_NAMES = frozenset({
        "SUM", "AVG", "TOTAL", "VARIANCE", "VARIANCE_POP", "VAR_POP", "VAR_SAMP", "STDDEV",
        "STDDEV_POP", "STDDEV_SAMP", "STD",
    }) | _PG_FLOAT8_STAT_FN_NAMES
    _STAT_FN_NAMES = frozenset({"VARIANCE", "VARIANCE_POP", "VAR_POP", "VAR_SAMP", "STDDEV", "STDDEV_POP",
                                "STDDEV_SAMP", "STD"})
    # Aggregate/window functions whose result type does not depend on their
    # argument: they never need a provable argument column.
    _ARG_TYPE_INDEPENDENT_FN_NAMES = frozenset({
        "COUNT", "ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "PERCENT_RANK", "CUME_DIST",
    })

    def _float_audit_nodes(self) -> List[FloatAuditNode]:
        """Every aggregate / window function of the whole query, each with
        the verdict of the ONE scope resolver (scope_resolver.ScopeResolver):
        whether its argument columns are declared base-table columns of a
        known type, whether its value reaches a stored column, and whether
        the engine's result depends on the order rows are read.

        Cached per compilation. Classification (order sensitivity), the
        provability guard (_refuse_unprovable_float_refresh_types) and the
        diagnostics all read this list; none resolves a column on its own."""
        cached = getattr(self, "_float_audit_cache", None)
        if cached is not None:
            return cached
        nodes: List[FloatAuditNode] = []
        self._float_audit_cache = nodes
        if self.dialect not in (Dialect.POSTGRES, Dialect.MYSQL):
            return nodes
        try:
            root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return nodes
        resolver = ScopeResolver(
            root, self._schemas_lower,
            common_type=lambda ts, has_null: self._common_storage_type(list(ts), has_null=has_null),
            literal_type=lambda lit: self._literal_storage_type(lit),
            expr_type=lambda e: self._float_resolver_expr_type(e),
        )
        self._float_resolver = resolver
        self._float_root = root
        sg = _sqlglot_dialect(self.dialect)
        for node in root.walk():
            window: Any = None
            if isinstance(node, sqlglot_exp.Window):
                window = node
                fn: Any = node.this
                if isinstance(fn, sqlglot_exp.Filter):
                    fn = fn.this
            elif isinstance(node, sqlglot_exp.Func):
                up = node.parent
                while isinstance(up, (sqlglot_exp.Dot, sqlglot_exp.Filter, sqlglot_exp.Column)):
                    up = up.parent
                if isinstance(up, sqlglot_exp.Window):
                    continue  # the call of a window function: audited with its OVER clause
                fn = node
            else:
                continue
            if fn is None:
                continue
            unwrapped_pg = _unwrap_pg_catalog_agg_node(fn, self.dialect)
            if isinstance(unwrapped_pg, sqlglot_exp.Func):
                fn = unwrapped_pg
            if not isinstance(fn, sqlglot_exp.Func):
                continue
            names = {fn.sql_name().upper(), str(getattr(fn, "name", "") or "").upper()} - {""}
            is_aggregate = isinstance(fn, sqlglot_exp.AggFunc) or bool(
                names & (self._ORDER_SENSITIVE_FN_NAMES | {"MIN", "MAX"})
            )
            if window is None and not is_aggregate:
                continue
            if names & self._ARG_TYPE_INDEPENDENT_FN_NAMES:
                continue
            site = window if window is not None else node
            status, per, reason = resolver.resolve_expr(fn)
            ordered = bool(names & self._ORDER_SENSITIVE_FN_NAMES)
            sensitive = False
            arg: Any = fn.this
            if isinstance(arg, sqlglot_exp.Distinct):
                arg = arg.expressions[0] if arg.expressions else None
            elif isinstance(fn, sqlglot_exp.Anonymous):
                arg = fn.expressions[0] if fn.expressions else None
            if ordered:
                is_stat = bool(names & self._STAT_FN_NAMES)
                exact = False
                synthetic = any(r.table is None for _, r in per)  # a set-operation column (common type)
                if (status == UNKNOWN or (status == BASE and synthetic)) and arg is not None and not isinstance(arg, str):
                    # An argument that is not a provable base column (derived
                    # table / CTE / window result ...): the classification the
                    # view always had; the provability guard refuses the
                    # views it would newly accept.
                    exact = self._float_check_ctx()._exact_numeric_precision_scale(arg.sql(dialect=sg)) is not None
                    if exact and status == UNKNOWN:
                        # The legacy classification reads the derived column's
                        # defining expression by NAME; it holds only if every
                        # declared column that expression reads is exact.
                        leaves = resolver.leaf_columns(arg)
                        exact = leaves is not None and all(
                            self._numeric_precision_scale_from_type(c.data_type) is not None for c in leaves
                        )
                elif status == BASE and arg is not None and not isinstance(arg, str):
                    scoped = arg.copy()
                    for orig, cp in zip(list(arg.find_all(sqlglot_exp.Column)), list(scoped.find_all(sqlglot_exp.Column))):
                        res = next(r for c, r in per if c is orig)
                        new = sqlglot_exp.column(orig.name, table=res.table)
                        if cp is scoped:
                            scoped = new
                        else:
                            cp.replace(new)
                    exact = self._exact_numeric_precision_scale(scoped.sql(dialect=sg)) is not None
                float8_stat = bool(names & self._PG_FLOAT8_STAT_FN_NAMES)
                if float8_stat:
                    # Fed in a total aggregate-level ORDER BY, the float8
                    # accumulation order is fixed: not plan-dependent.
                    order = fn.find(sqlglot_exp.Order)
                    if order is not None and self._order_keys_cover_every_primary_key(
                        [o.this for o in order.expressions], fn
                    ):
                        float8_stat = False
                        exact = True
                if not exact and self._bound_output_is_exact(site, root):
                    # The engine itself types this output column: an exact
                    # numeric result means an exact accumulator. (A float
                    # result does not mean a float accumulator: PERCENTILE_CONT
                    # of integers is DOUBLE PRECISION.)
                    exact = True
                sensitive = (is_stat and self.dialect == Dialect.MYSQL) or float8_stat or not exact
            nodes.append(FloatAuditNode(
                site=site, fn_node=fn, sql=site.sql(dialect=sg), fn_sql=fn.sql(dialect=sg), is_window=window is not None,
                reaches=self._float_node_reaches_output(site), final=self._float_node_is_final(site),
                status=status, per=per, reason=reason, order_sensitive=sensitive,
                compound_expr=self._float_node_compound_top(site),
                derived_name=self._float_node_derived_name(site),
                in_derived=self._float_node_in_derived(site),
            ))
        # A value computed inside a derived table / CTE / LATERAL reaches a
        # stored column only through the outer references to its output column.
        # Fail closed: a star anywhere, an unnamed or set-operation column, or
        # any reaching reference by that name (COUNT arguments excepted, they
        # never decide a type) keeps it reaching.
        has_star = any(
            not isinstance(st.parent, sqlglot_exp.Count) for st in root.find_all(sqlglot_exp.Star)
        )
        if not has_star:
            referenced: Set[str] = set()
            for col in root.find_all(sqlglot_exp.Column):
                anc, in_count = col.parent, False
                while anc is not None and not isinstance(anc, sqlglot_exp.Select):
                    if isinstance(anc, sqlglot_exp.Count):
                        in_count = True
                        break
                    anc = anc.parent
                if not in_count and self._float_node_reaches_output(col):
                    referenced.add((col.name or "").lower())
            for n in nodes:
                if n.derived_name is not None and n.derived_name not in referenced:
                    n.reaches = False
        return nodes

    def _bound_output_is_exact(self, site: Any, root: Any) -> bool:
        """For the output column that ``site`` is the whole expression of, in
        the outermost SELECT: whether the engine's bound type
        (MaterializedViewManager._with_bound_view) is an exact numeric type.
        False offline and for any other node."""
        if not self.view.native_result_types or not isinstance(root, sqlglot_exp.Select):
            return False
        node = site.parent if isinstance(site.parent, sqlglot_exp.Alias) else site
        types = self.view.native_result_types
        if node.parent is not root or node.arg_key != "expressions" or node.index is None or len(types) != len(root.expressions):
            return False
        return _is_exact_numeric_type(types[node.index][1], _sqlglot_dialect(self.dialect))

    @staticmethod
    def _float_node_in_derived(node: Any) -> bool:
        """True when the node lies inside the body of a derived table, a CTE or
        a LATERAL subquery (whose columns feed the enclosing query)."""
        cur = node
        while cur.parent is not None:
            parent = cur.parent
            if isinstance(parent, sqlglot_exp.CTE):
                return True
            if isinstance(cur, sqlglot_exp.Subquery) and isinstance(
                parent, (sqlglot_exp.From, sqlglot_exp.Join, sqlglot_exp.Lateral)
            ):
                return True
            cur = parent
        return False

    @staticmethod
    def _float_node_derived_name(node: Any) -> Optional[str]:
        """Output column name of the derived table / CTE / LATERAL projection
        item that holds the node, or None (top-level, set-operation branch,
        unnamed item, anywhere else)."""
        cur = node
        for _ in range(64):
            child, parent = cur, cur.parent
            while parent is not None and not isinstance(parent, sqlglot_exp.Select):
                child, parent = parent, parent.parent
            if parent is None or child.arg_key != "expressions":
                return None
            name = (child.alias_or_name or "").lower()
            holder = parent.parent
            if isinstance(holder, sqlglot_exp.CTE):
                return name or None
            if isinstance(holder, sqlglot_exp.Subquery):
                up = holder.parent
                if isinstance(up, (sqlglot_exp.From, sqlglot_exp.Join, sqlglot_exp.Lateral)) or (
                    isinstance(up, sqlglot_exp.Select) and holder.arg_key in ("from_", "from")
                ):
                    return name or None
                cur = holder  # a scalar subquery inside an expression: keep climbing
                continue
            return None
        return None

    @staticmethod
    def _float_node_reaches_output(node: Any) -> bool:
        """Whether the node's value can flow into a stored column. Only
        WHERE/HAVING/GROUP/ORDER/ON/QUALIFY positions (also inside nested
        subqueries) provably cannot; every projection, derived table, CTE
        and LATERAL body is treated as reaching (fail closed)."""
        child, parent = node, node.parent
        while parent is not None:
            if isinstance(parent, sqlglot_exp.Select):
                if child.arg_key not in ("expressions", "from_", "from", "joins", "with_", "with"):
                    return False
            elif isinstance(parent, sqlglot_exp.Join):
                if child.arg_key in ("on", "using"):
                    return False
            elif isinstance(parent, sqlglot_exp.CTE):
                return True
            child, parent = parent, parent.parent
        return True

    @staticmethod
    def _float_node_compound_top(node: Any) -> Optional[Any]:
        """The whole projection-item expression when the node sits inside a
        larger expression of its select item (SUM(x) * 2, COALESCE(MAX(x), 0),
        a + b); None for a bare call (optionally FILTERed / parenthesized)."""
        cur = node
        while cur.parent is not None and not isinstance(cur.parent, sqlglot_exp.Select):
            parent = cur.parent
            if isinstance(parent, sqlglot_exp.Alias):
                return None
            if not isinstance(parent, (sqlglot_exp.Filter, sqlglot_exp.Paren, sqlglot_exp.Dot, sqlglot_exp.Column)):
                top = parent
                while top.parent is not None and not isinstance(top.parent, (sqlglot_exp.Select, sqlglot_exp.Alias)):
                    top = top.parent
                return top
            cur = parent
        return None

    @staticmethod
    def _float_node_is_final(node: Any) -> bool:
        """True for a node directly in the projection of a final SELECT: the
        top-level query or a branch of a top-level set operation (not a
        derived table, CTE, LATERAL or subquery)."""
        child, parent = node, node.parent
        while parent is not None and not isinstance(parent, sqlglot_exp.Select):
            child, parent = parent, parent.parent
        if parent is None or child.arg_key != "expressions":
            return False
        sel = parent
        p = sel.parent
        while p is not None:
            if isinstance(p, sqlglot_exp.SetOperation) or (
                isinstance(p, sqlglot_exp.Subquery) and isinstance(p.parent, sqlglot_exp.SetOperation)
            ):
                p = p.parent
                continue
            return False
        return True

    def _float_check_ctx(self) -> Any:
        """The context that classifies top-level aggregates: the view, or for a
        UNION ALL aggregate view the context over the branches' common types."""
        key = id(getattr(self, "_working_select_items", None))
        cached = getattr(self, "_float_check_ctx_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        branches = self._float_union_branch_specs()
        ctx = self._union_all_common_ctx(branches, self._float_union_arm_tree(branches)) if branches else self
        self._float_check_ctx_cache = (key, ctx)
        return ctx

    def _float_union_arm_tree(self, branches: Sequence[Any]) -> Any:
        """The set-operation tree over ``branches`` (PostgreSQL resolves the
        common type pairwise along it, see ``_set_operation_arm_tree``), or
        None (one flat chain) when the view's arms do not match the branches."""
        try:
            leaves, tree = _set_operation_arm_tree(parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect))
        except sqlglot.errors.SqlglotError:
            return None
        return tree if len(leaves) == len(branches) else None

    def _float_union_branch_specs(self) -> Optional[Sequence[Any]]:
        """Per-branch view specs of a UNION ALL aggregate view (None otherwise)."""
        key = id(getattr(self, "_working_select_items", None))
        cached = getattr(self, "_float_branch_specs_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        uall_branches = getattr(self, "_union_all_branch_specs", None)
        if not uall_branches and "UNION" in (self.view.raw_select_sql or "").upper():
            meta = self._extract_union_all_agg_metadata()
            if meta is not None:
                uall_branches = tuple(meta[2])
        result = uall_branches or None
        self._float_branch_specs_cache = (key, result)
        return result

    def _order_sensitive_float_items(self) -> List[Tuple[str, str]]:
        """(column, expression) of every aggregate whose PostgreSQL/MySQL/
        MariaDB result depends on the order the plan reads the rows: SUM/AVG/
        TOTAL over approximate (or not provably exact) arguments and VAR/
        STDDEV in DOUBLE (MySQL/MariaDB every type), plain or window, at any
        nesting level. An argument is exact only when the scope resolver
        proves every column to be a declared base-table column of an exact
        type; the legacy top-level classification (which can only add)
        is kept for UNION ALL common types. SQLite: see _sqlite_float_nodes."""
        if self.dialect == Dialect.SQLITE:
            return self._owner_items([sql for sql, _ in self._sqlite_float_nodes()])
        if self.dialect not in (Dialect.POSTGRES, Dialect.MYSQL):
            return []
        items = getattr(self, "_working_select_items", None) or self.view.select_items
        # A UNION ALL of aggregate branches classifies its columns over the
        # common type of all branches (a float in any branch makes it float).
        uall_branches = self._float_union_branch_specs()
        check_ctx: Any = self
        if uall_branches:
            try:
                check_ctx = self._union_all_common_ctx(uall_branches, self._float_union_arm_tree(uall_branches))
            except UnsupportedMaterializedViewError:
                # No modelled common type (e.g. a lossy REAL set-operation chain,
                # refused for the incremental strategies): classify conservatively,
                # every SUM/TOTAL/AVG/VAR/STDDEV as floating point (exact full
                # refresh, or that refusal when the refresh is typed by the same
                # model). Other aggregates (MIN/MAX, COUNT) are never order-sensitive.
                check_ctx = None
        bound = dict(self.view.native_result_types)
        sg = _sqlglot_dialect(self.dialect)

        def sensitive(it: SelectItem) -> bool:
            if not it.is_aggregate:
                return False
            t = bound.get(it.alias.lower())
            if t is not None and _is_exact_numeric_type(t, sg):
                # The engine's own type of the output column (live
                # registration): an exact numeric result has an exact
                # accumulator.
                return False
            if check_ctx is None:
                return it.agg_func in (
                    AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG,
                    AggFunc.VAR_POP, AggFunc.VAR_SAMP, AggFunc.STDDEV_POP, AggFunc.STDDEV_SAMP,
                )
            return check_ctx._is_order_sensitive_aggregate(it)

        out: List[Tuple[str, str]] = [(it.alias, it.raw_expr) for it in items if sensitive(it)]
        norm = lambda t: "".join(t.split()).lower()  # noqa: E731
        # The resolver-based verdicts plus the legacy window classification
        # (the union only ever classifies MORE aggregates as order-sensitive,
        # never fewer than before the resolver).
        found = [n.sql for n in self._float_audit_nodes() if n.order_sensitive]
        found += self._legacy_window_order_sensitive_exprs()
        for sql in dict.fromkeys(found):
            owner = [it for it in self.view.select_items if norm(sql) in norm(it.raw_expr)]
            if owner:
                out += [(it.alias, it.raw_expr) for it in owner]
            elif all(norm(sql) not in norm(x) for _, x in out):
                out.append(("", sql))
        return list(dict.fromkeys(out))

    def _owner_items(self, sqls: Sequence[str]) -> List[Tuple[str, str]]:
        """(column, expression) of the select items containing each SQL text
        (("", sql) when no select item contains it)."""
        def norm(t: str) -> str:
            # Rendered through sqlglot so VAR_POP / VARIANCE_POP spellings agree.
            try:
                t = parse_sql_ast(t, dialect=self.dialect).sql(dialect=_sqlglot_dialect(self.dialect))
            except sqlglot.errors.SqlglotError:
                pass
            return "".join(t.split()).lower()

        out: List[Tuple[str, str]] = []
        for sql in dict.fromkeys(sqls):
            owner = [it for it in self.view.select_items if norm(sql) in norm(it.raw_expr)]
            if owner:
                out += [(it.alias, it.raw_expr) for it in owner]
            elif all(norm(sql) not in norm(x) for _, x in out):
                out.append(("", sql))
        return list(dict.fromkeys(out))

    _SQLITE_SUM_FN_NAMES = frozenset({"SUM", "AVG", "TOTAL"})
    # sqlean's stats extension: floating-point variance/deviation accumulators. Measured on sqlean 3.55 (30 row
    # permutations of one multiset): the results differ in their last bits (stats_var* 5 values, stats_stddev* 3),
    # so the live result depends on the plan's row order exactly like SUM over floats. Its percentile aggregates
    # (stats_median, stats_p*, stats_perc) sort their input and returned one value in every permutation: not listed.
    _SQLITE_FLOAT_ACCUMULATOR_FN_NAMES = frozenset({
        "STATS_VAR", "STATS_VAR_POP", "STATS_VAR_SAMP", "STATS_STDDEV", "STATS_STDDEV_POP", "STATS_STDDEV_SAMP",
    })

    _SQLITE_ROWID_NAMES = frozenset({"rowid", "_rowid_", "oid"})
    # Operators whose SQLite value is an INTEGER (or NULL) whatever their operands: comparisons and boolean operators
    # yield 0/1. Nothing can replace them.
    _SQLITE_INTEGER_OPERATORS = (
        sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE,
        sqlglot_exp.NullSafeEQ, sqlglot_exp.NullSafeNEQ, sqlglot_exp.Is, sqlglot_exp.In, sqlglot_exp.Between,
        sqlglot_exp.Not, sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Exists,
    )
    # Operators SQLite implements by calling a function of that name, which an application may replace:
    # ``x LIKE y`` is like(y, x), ``x GLOB y`` is glob(y, x).
    _SQLITE_OPERATOR_FUNCTIONS = {sqlglot_exp.Like: "LIKE", sqlglot_exp.Glob: "GLOB"}
    # The built-in calls whose value is an INTEGER (or NULL) whatever their operands (LENGTH counts characters, INSTR
    # is a position, UNICODE a code point, COUNT and the ranking window functions count rows), or that return one of
    # their operands (integer when every operand is): the name SQLite is called with -> the sqlglot classes it may
    # be read into. The name is the one written in the SQL (see _sqlite_written_name), never a class's own.
    _SQLITE_INTEGER_FUNCTIONS = (
        sqlglot_exp.Length, sqlglot_exp.StrPosition, sqlglot_exp.Unicode, sqlglot_exp.Count,
        sqlglot_exp.RowNumber, sqlglot_exp.Rank, sqlglot_exp.DenseRank, sqlglot_exp.Ntile,
    )
    _SQLITE_BUILTIN_CALLS: Dict[str, Tuple[type, ...]] = {
        "LENGTH": (sqlglot_exp.Length,), "INSTR": (sqlglot_exp.StrPosition,), "UNICODE": (sqlglot_exp.Unicode,),
        "COUNT": (sqlglot_exp.Count,), "ROW_NUMBER": (sqlglot_exp.RowNumber,), "RANK": (sqlglot_exp.Rank,),
        "DENSE_RANK": (sqlglot_exp.DenseRank,), "NTILE": (sqlglot_exp.Ntile,),
        "COALESCE": (sqlglot_exp.Coalesce,), "IFNULL": (sqlglot_exp.Coalesce,), "IIF": (sqlglot_exp.If,),
        "NULLIF": (sqlglot_exp.Nullif,), "MIN": (sqlglot_exp.Min, sqlglot_exp.Least),
        "MAX": (sqlglot_exp.Max, sqlglot_exp.Greatest),
    }

    @classmethod
    def _sqlite_trusted_call_tokens(cls, sql: str) -> Dict[str, int]:
        """How many times each name of ``_SQLITE_BUILTIN_CALLS`` is written as a call (a plain word before a
        parenthesis) in ``sql``; {} when it cannot be tokenized."""
        try:
            tokens = sqlglot.tokens.Tokenizer().tokenize(sql)
        except sqlglot.errors.SqlglotError:
            return {}
        counts: Dict[str, int] = {}
        for token, following in zip(tokens, tokens[1:]):
            name = token.text.upper()
            if (
                following.token_type == SQLGlotTokenType.L_PAREN
                and token.token_type not in (SQLGlotTokenType.STRING, SQLGlotTokenType.IDENTIFIER)
                and name in cls._SQLITE_BUILTIN_CALLS
            ):
                counts[name] = counts.get(name, 0) + 1
        return counts

    def _sqlite_text_names_the_users_calls(self) -> bool:
        """Whether the text the view is maintained from still names its calls as the user wrote them. matview
        rewrites that text (a plain view inlined, a CTE or derived table inlined) and sqlglot renames functions when
        it renders (``char_length`` -> ``LENGTH``, ``nvl`` -> ``COALESCE``), which would make an application function
        look like the built-in. Never when a plain view was inlined; otherwise only when every trusted name is
        written as often as in the user's own text (a rename moves a call from one name to another, a duplicated or
        dropped call changes a count), whichever way the text was rewritten."""
        if self.raw_view.referenced_plain_views:
            return False
        user_sql = self.raw_view.original_select_sql or self.raw_view.raw_select_sql
        return self._sqlite_trusted_call_tokens(self.view.raw_select_sql) == self._sqlite_trusted_call_tokens(user_sql)

    @staticmethod
    def _sqlite_user_source(node: Any) -> Optional[str]:
        """The SQL text, as the user wrote it, that ``node`` was parsed from; None when the text is not the user's
        own (matview regenerated it: a plain view inlined, a generated column's expression rendered by sqlglot),
        since sqlglot renames functions (``char_length`` -> ``LENGTH``, ``nvl`` -> ``COALESCE``) and CAST types when it
        renders. Only the trees parsed from the user's own text carry a ``source_sql``."""
        while node is not None:
            if "source_sql" in node.meta:
                return node.meta["source_sql"]
            node = node.parent
        return None

    @classmethod
    def _sqlite_written_name(cls, node: Any) -> Optional[str]:
        """UPPER name a call is written with in the SQL, read back from the source text at the position sqlglot
        recorded for the call (its ``start`` / ``end`` meta), or None when that cannot be recovered: the call came
        from other syntax, or the position or text is not that of a plain unquoted name. sqlglot reads many names
        into one class (``CHAR_LENGTH``, ``LEN`` into Length, ``NVL`` into Coalesce, ``GREATEST`` into Greatest);
        what SQLite calls is what is written."""
        start, end = node.meta.get("start"), node.meta.get("end")
        source = cls._sqlite_user_source(node)
        if start is None or end is None or source is None:
            return None
        text = source[start:end + 1]
        return text.upper() if text.isascii() and text.isidentifier() else None

    def _sqlite_builtin_runs(self, node: Any) -> bool:
        """Whether the call or operator ``node`` runs SQLite's own implementation: the name it is written with is a
        built-in of the connection that no application function replaces, and sqlglot read it into a class that name
        can be (``_SQLITE_BUILTIN_CALLS``). A call whose written name cannot be recovered is not trusted, nor is any
        call when the connection's function catalog was not read or is empty. This is the single decision point for
        trusting a built-in by name."""
        builtins = self.view.sqlite_builtin_functions
        if not builtins or self._sqlite_user_source(node) is None:
            return False
        written = self._sqlite_written_name(node)  # None unless the text is the user's own
        if type(node) in self._SQLITE_OPERATOR_FUNCTIONS:
            # ``x LIKE y`` has no position of its own; ``LIKE(y, x)`` is written as the function.
            operator = self._SQLITE_OPERATOR_FUNCTIONS[type(node)]
            return (node.meta.get("start") is None or written == operator) and operator in builtins
        if written is None or written not in builtins:
            return False
        return type(node) in self._SQLITE_BUILTIN_CALLS.get(written, ())

    def _sqlite_boolean_is_literal(self, root: Any) -> bool:
        """Whether a bare TRUE / FALSE is the literal: SQLite reads a column of that name instead, wherever one is
        visible, so the literal is trusted only when no column of any table, alias, CTE or derived table of the
        view is named TRUE or FALSE (ASCII case folded)."""
        keywords = {"true", "false"}
        if any(ascii_fold(c) in keywords for ts in self.schemas.values() for c in ts.columns):
            return False
        named = [ascii_fold(a.alias) for a in root.find_all(sqlglot_exp.Alias)]
        named += [ascii_fold(c.name) for ta in root.find_all(sqlglot_exp.TableAlias) for c in ta.columns]
        return not keywords & set(named)

    def _sqlite_provably_integer(self, arg: Any, root: Any, seen: FrozenSet[int] = frozenset()) -> bool:
        """SQLite: whether every value of ``arg`` is an INTEGER or NULL (never REAL, TEXT or BLOB), so that a SUM
        over it is exact whatever the row order. Provable BY CONSTRUCTION: only the forms listed here are, and
        anything else is not. An integer literal (TRUE / FALSE where no column has that name), ``CAST(... AS
        INTEGER)`` (fractions truncated, TEXT converted), a comparison or boolean operator (LIKE and GLOB while no
        application function replaces them), LENGTH, INSTR, UNICODE, COUNT and the ranking window functions,
        COALESCE / NULLIF / IIF / MIN / MAX of provable operands (each only while its built-in runs: see
        _sqlite_builtin_runs), a CASE whose every result is provable, an INTEGER PRIMARY KEY rowid alias or the
        implicit rowid, a bare non-generated INT/INTEGER column of a STRICT table, and a column of a subquery or CTE
        whose defining expression is provable. Arithmetic is unprovable (an int64 overflow yields REAL), and so are
        ABS and SUM (they raise "integer overflow" in the trigger that evaluates them rather than on a read of the
        live view), and any other column (a non-STRICT column stores 1.5 as REAL whatever its declared type).
        ``seen`` guards a recursive CTE."""
        while isinstance(arg, (sqlglot_exp.Paren, sqlglot_exp.Alias)):
            arg = arg.this
        limit = 2 ** 63 - 1
        if isinstance(arg, sqlglot_exp.Neg) and isinstance(arg.this, sqlglot_exp.Literal):
            arg, limit = arg.this, 2 ** 63  # a negative integer literal
        if isinstance(arg, sqlglot_exp.Literal):
            text = str(arg.this)
            # SQLite reads a literal outside int64 as REAL.
            return not arg.args.get("is_string") and is_unsigned_int_literal(text) and int(text) <= limit
        if isinstance(arg, sqlglot_exp.Boolean):
            return self._sqlite_boolean_is_literal(root)
        if isinstance(arg, self._SQLITE_INTEGER_OPERATORS):
            return True
        if type(arg) in self._SQLITE_OPERATOR_FUNCTIONS:
            return self._sqlite_builtin_runs(arg)
        if isinstance(arg, sqlglot_exp.Cast):
            # CAST applies the affinity of the type name AS WRITTEN (sqlglot
            # normalizes LONG to BIGINT, but SQLite gives LONG NUMERIC affinity):
            # INTEGER affinity, the only one that always yields an integer, is a
            # type name containing "INT".
            return "INT" in self._sqlite_cast_type_texts().get(id(arg), "").upper()
        if isinstance(arg, sqlglot_exp.Column):
            return self._sqlite_column_is_integer(arg, root, seen)
        if isinstance(arg, sqlglot_exp.Case):
            results = [i.args.get("true") for i in arg.args.get("ifs") or []] + [arg.args.get("default")]
            # A missing ELSE and a literal NULL result are NULL: no value of another storage class.
            return all(
                r is None or isinstance(r, sqlglot_exp.Null) or self._sqlite_provably_integer(r, root, seen)
                for r in results
            )
        if isinstance(arg, (sqlglot_exp.Window, sqlglot_exp.Filter)):
            return self._sqlite_provably_integer(arg.this, root, seen)
        if not isinstance(arg, sqlglot_exp.Func) or not self._sqlite_builtin_runs(arg):
            return False
        if isinstance(arg, self._SQLITE_INTEGER_FUNCTIONS):
            return True
        operands: List[Any]
        if isinstance(arg, (sqlglot_exp.Least, sqlglot_exp.Greatest, sqlglot_exp.Coalesce)):
            operands = [arg.this, *arg.expressions]
        elif isinstance(arg, sqlglot_exp.If):
            operands = [arg.args.get("true"), arg.args.get("false")]
        elif isinstance(arg, (sqlglot_exp.Nullif, sqlglot_exp.Min, sqlglot_exp.Max)):
            operands = [arg.this]
        else:
            return False
        return all(
            o is None or self._sqlite_provably_integer(o.expressions[0] if isinstance(o, sqlglot_exp.Distinct) else o, root, seen)
            for o in operands
        )

    def _sqlite_column_is_integer(self, col: Any, root: Any, seen: FrozenSet[int]) -> bool:
        """Whether every value of a column reference is an INTEGER or NULL (see _sqlite_provably_integer)."""
        source = self._sqlite_column_source(col, root)
        if isinstance(source, TableSchema):
            declared = {ascii_fold(c): d for c, d in source.columns.items()}.get(ascii_fold(col.name))
            if declared is None:
                # No declared column of that name: the implicit rowid of a table that has one.
                return ascii_fold(col.name) in self._SQLITE_ROWID_NAMES and not source.without_rowid
            # An INTEGER PRIMARY KEY is the rowid itself: always an integer, STRICT or not.
            if declared.is_rowid_alias:
                return True
            if norm_type(declared.data_type) not in ("INT", "INTEGER"):
                return False  # another affinity converts an integer (REAL, TEXT) or none is applied
            if declared.generated:
                # STRICT does not type-check generated columns (SQLite 3.46 and older store REAL in a GENERATED
                # INTEGER column): it is an integer when its expression is, in STRICT and plain tables alike.
                return id(declared) not in seen and self._sqlite_generated_is_integer(source, declared, seen)
            return source.strict
        if source is None or id(source) in seen:
            return False
        outputs = self._sqlite_derived_outputs(source, col.name)
        return outputs is not None and all(
            self._sqlite_provably_integer(o, root, seen | {id(source)}) for o in outputs
        )

    def _sqlite_generated_is_integer(self, table: TableSchema, column: ColumnDef, seen: FrozenSet[int]) -> bool:
        """Whether the expression of a generated column of ``table`` is provably an integer (see
        _sqlite_provably_integer), judged over the table it belongs to."""
        if not column.generation_expr:
            return False
        try:
            expr = parse_sql_ast(column.generation_expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return False
        # (the stored expression is rendered by sqlglot, not the user's text: no call is trusted by name in it)
        scope = sqlglot_exp.select(expr).from_(sqlglot_exp.Table(this=sqlglot_exp.to_identifier(table.name, quoted=True)))
        return self._sqlite_provably_integer(scope.expressions[0], scope, seen | {id(column)})

    @staticmethod
    def _sqlite_derived_outputs(body: Any, name: str) -> Optional[List[Any]]:
        """The expression(s) a subquery or CTE body (a SELECT, or a set operation of SELECTs) produces for its
        output column ``name``, one per branch; None when the column cannot be located (a ``*``, a repeated name)."""
        branches: List[Any] = []
        stack = [body]
        while stack:
            node = stack.pop()
            if isinstance(node, sqlglot_exp.Subquery):
                node = node.this
            if isinstance(node, sqlglot_exp.SetOperation):
                stack += [node.expression, node.this]
            elif isinstance(node, sqlglot_exp.Select):
                branches.append(node)
            else:
                return None
        first = branches[0]  # the left-most branch names the columns
        if any(
            isinstance(p.unalias(), sqlglot_exp.Star)
            or (isinstance(p.unalias(), sqlglot_exp.Column) and isinstance(p.unalias().this, sqlglot_exp.Star))
            for b in branches
            for p in b.expressions
        ):  # `*` or `alias.*` (not COUNT(*)) hides the names
            return None
        names = [ascii_fold(p.alias_or_name) for p in first.expressions]
        if names.count(ascii_fold(name)) != 1:
            return None
        at = names.index(ascii_fold(name))
        if any(len(b.expressions) != len(names) for b in branches):
            return None
        return [b.expressions[at] for b in branches]

    def _sqlite_cast_type_texts(self) -> Dict[int, str]:
        """id(Cast node of the classification tree) -> the CAST's type name as
        written in the definition, from the token stream (textual order; empty
        when the CASTs cannot be matched one to one, which fails closed)."""
        cached = getattr(self, "_sqlite_cast_texts", None)
        if cached is not None:
            return cached
        out: Dict[int, str] = {}
        self._sqlite_cast_texts = out
        root = getattr(self, "_sqlite_float_root", None)
        if root is None or self._sqlite_user_source(root) is None:
            return out  # a CAST type of regenerated text is not what the user wrote
        try:
            tokens = sqlglot.tokens.Tokenizer().tokenize(self.view.raw_select_sql)
        except sqlglot.errors.SqlglotError:
            return out
        texts: List[str] = []
        k = 0
        while k < len(tokens):
            if tokens[k].text.upper() == "CAST" and tokens[k].token_type != SQLGlotTokenType.STRING \
                    and k + 1 < len(tokens) \
                    and tokens[k + 1].token_type == SQLGlotTokenType.L_PAREN:
                depth, j, as_at = 0, k + 1, -1
                while j < len(tokens):
                    tt = tokens[j].token_type
                    if tt == SQLGlotTokenType.L_PAREN:
                        depth += 1
                    elif tt == SQLGlotTokenType.R_PAREN:
                        depth -= 1
                        if depth == 0:
                            break
                    elif tt == SQLGlotTokenType.ALIAS and depth == 1:
                        as_at = j
                    j += 1
                texts.append(" ".join(t.text for t in tokens[as_at + 1:j]) if as_at >= 0 else "")
            k += 1
        casts = [n for n in root.find_all(sqlglot_exp.Cast, bfs=False)]
        if len(casts) == len(texts):
            out.update({id(c): t for c, t in zip(casts, texts)})
        return out

    def _sqlite_column_table(self, col: Any, root: Any) -> Any:
        """The base TableSchema a column of ``root`` reads, or None (derived
        table, CTE, ambiguous or unknown)."""
        source = self._sqlite_column_source(col, root)
        return source if isinstance(source, TableSchema) else None

    @staticmethod
    def _sqlite_visible_cte(table: Any) -> Optional[Tuple[Any]]:
        """``(body,)`` of the CTE an unqualified table reference names, resolved by lexical scope: SQLite makes
        every CTE of a WITH visible to the statement that owns it, to that statement's nested scopes and to the
        other CTEs of the same WITH (before or after), and to nothing outside. The innermost declaration wins.
        ``(None,)`` when the name cannot be told apart by name (declared twice in one WITH, given a column list,
        or recursive); None when it names no CTE at all, so the name is a base table."""
        name = ascii_fold(table.name)
        node = table.parent
        while node is not None:
            with_node = node.args.get("with_") or node.args.get("with")
            if isinstance(with_node, sqlglot_exp.With):
                found = [c for c in with_node.expressions if isinstance(c, sqlglot_exp.CTE) and ascii_fold(c.alias or "") == name]
                if found:
                    unusable = len(found) > 1 or found[0].args["alias"].columns or with_node.args.get("recursive")
                    return (None,) if unusable else (found[0].this,)
            node = node.parent
        return None

    def _sqlite_column_source(self, col: Any, root: Any) -> Any:
        """What a column of ``root`` reads: the base TableSchema (a table of the
        main schema), the body (SELECT or set operation) of the derived table
        or CTE it comes from, or None (ambiguous, another schema, unknown)."""
        sel = col.find_ancestor(sqlglot_exp.Select)
        if sel is None:
            return None
        schemas = {ascii_fold(k): ts for k, ts in self.schemas.items()}  # SQLite folds ASCII case only
        sources: Dict[str, Any] = {}
        from_ = sel.args.get("from_") or sel.args.get("from")
        nodes = ([from_.this] if from_ is not None else []) + [j.this for j in sel.args.get("joins") or []]
        for n in nodes:
            src: Any = None
            if isinstance(n, sqlglot_exp.Table):
                db = n.args.get("db")
                visible = self._sqlite_visible_cte(n) if not db else None
                if visible is not None:
                    src = visible[0]
                elif db is None or ascii_fold(db.name) == "main":
                    src = schemas.get(ascii_fold(n.name))
            elif isinstance(n, sqlglot_exp.Subquery):
                alias = n.args.get("alias")
                # A column list renames the body's columns by position: not resolvable by name.
                src = None if alias is not None and alias.columns else n.this
            sources[ascii_fold(getattr(n, "alias_or_name", "") or "")] = src
        if col.table:
            return sources.get(ascii_fold(col.table))
        name = ascii_fold(col.name)

        def has(src: Any) -> bool:
            if isinstance(src, TableSchema):
                return name in {ascii_fold(c) for c in src.columns} or (
                    name in self._SQLITE_ROWID_NAMES and not src.without_rowid
                )
            return True  # a derived body may expose the name (a `*` hides it): an unresolved candidate

        hits = [src for src in sources.values() if src is None or has(src)]
        return hits[0] if len(hits) == 1 else None

    def _is_sqlite_float_accumulator(self, upper_name: str) -> bool:
        """Whether a call of ``upper_name`` is a sqlean floating-point accumulator. When the connection's catalog
        was read, the name must be one it defines as an aggregate (an application scalar of the same name is not)."""
        if upper_name not in self._SQLITE_FLOAT_ACCUMULATOR_FN_NAMES:
            return False
        return not self.view.functions_classified or upper_name in {n.upper() for n in self._native_aggregate_names()}

    def _sqlite_float_nodes(self) -> List[Tuple[str, Any]]:
        """SQLite: (sql, function node) of every SUM/AVG/TOTAL (plain or
        window, any nesting) whose argument is not provably INTEGER, and of
        every VAR/STDDEV (computed in floating point). SQLite accumulates such
        values with order-dependent (Kahan-Babuska-Neumaier) floating point,
        and ANALYZE alone can change the plan's row order (measured: a group
        SUM went from 5.3999999999999995 to 5.4 with no write)."""
        cached = getattr(self, "_sqlite_float_cache", None)
        if cached is not None:
            return cached
        out: List[Tuple[str, Any]] = []
        self._sqlite_float_cache = out
        try:
            root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return out
        if self._sqlite_text_names_the_users_calls():
            root.meta["source_sql"] = self.view.raw_select_sql  # the text the calls' positions refer to
        self._sqlite_float_root = root
        for fn in root.find_all(sqlglot_exp.Func):
            name = (fn.name if isinstance(fn, sqlglot_exp.Anonymous) else fn.sql_name()).upper()
            is_stat = (
                name in self._STAT_FN_NAMES
                or self._is_sqlite_float_accumulator(name)
                or isinstance(
                    fn, (sqlglot_exp.Variance, sqlglot_exp.VariancePop, sqlglot_exp.Stddev,
                         sqlglot_exp.StddevPop, sqlglot_exp.StddevSamp)
                )
            )
            if not is_stat and name not in self._SQLITE_SUM_FN_NAMES:
                continue
            arg: Any = fn.expressions[0] if isinstance(fn, sqlglot_exp.Anonymous) and fn.expressions else fn.this
            if isinstance(arg, sqlglot_exp.Distinct):
                arg = arg.expressions[0] if arg.expressions else None
            if arg is None or isinstance(arg, sqlglot_exp.Star):
                continue
            if is_stat or not self._sqlite_provably_integer(arg, root):
                out.append((fn.sql(dialect="sqlite"), fn))
        return out

    def _float_guard_applies(self, nodes: List[FloatAuditNode]) -> bool:
        """The provability guard covers what the refresh default newly accepts:
        views with an order-sensitive aggregate in a top-level projection or a
        window function anywhere (before the default, the limitation refused
        exactly those). An order-sensitive aggregate found only in a WHERE /
        HAVING / ON subquery or an unreferenced derived table changes no stored
        type: such a view keeps the type derivation it always had."""
        items = getattr(self, "_working_select_items", None) or self.view.select_items
        check_ctx = self._float_check_ctx()
        legacy_top = any(it.is_aggregate and check_ctx._is_order_sensitive_aggregate(it) for it in items)
        return (
            legacy_top
            or any(n.order_sensitive and (n.final or n.is_window or (n.reaches and not n.in_derived)) for n in nodes)
            or bool(self._legacy_window_order_sensitive_exprs())
        )

    def _table_instances(self, node: Any, root: Any, depth: int = 0) -> int:
        """How many table instances are read TOGETHER to produce the rows of
        ``node``: a join or a subquery adds them up, the branches of a set
        operation are read one after the other (the largest branch counts), a
        non-recursive CTE reference counts its body, a recursive self-reference
        counts one."""
        ctes: Dict[str, Any] = {}
        for c in root.find_all(sqlglot_exp.CTE):
            if c.alias:
                ctes[c.alias.lower()] = c
        active: Set[int] = set()

        def cnt(n: Any, d: int) -> int:
            if d > 64:
                return 99
            if isinstance(n, sqlglot_exp.SetOperation):
                return max(cnt(n.this, d + 1), cnt(n.expression, d + 1))
            if isinstance(n, (sqlglot_exp.With, sqlglot_exp.CTE)):
                return 0  # a CTE body counts where it is referenced
            if isinstance(n, sqlglot_exp.Table):
                cte = ctes.get(n.name.lower()) if n.name and not n.args.get("db") else None
                if cte is None or id(cte) in active:
                    return 1
                active.add(id(cte))
                try:
                    return max(1, cnt(cte.this, d + 1))
                finally:
                    active.discard(id(cte))
            return sum(cnt(c, d + 1) for c in n.iter_expressions())

        return cnt(node, depth)

    def _refuse_plan_dependent_float_order(self) -> None:
        """MySQL/MariaDB: the full refresh runs inside the maintenance
        statement and a later read of the original view can choose another join
        order (measured on MySQL 8.4: the refresh gave ...001, SELECT / CTAS /
        INSERT..SELECT ...002 for `SUM(tb.x) FROM ta JOIN tb USING (g, x)`; and a
        MariaDB window SUM over a join returned different LIVE values across
        runs). A floating-point sum over rows read through a multi-table plan
        is therefore not exact by construction: refused under the exact
        default (the relaxed opt-in remains). A single-table query reads its
        rows in one fixed order and stays exact. PostgreSQL keeps the full
        refresh (no mismatch found; the plan-dependence is documented)."""
        n_tables = self._plan_dependent_float_tables()
        if n_tables:
            listed = ", ".join(dict.fromkeys(e for _, e in self._order_sensitive_float_items()))
            engine = "MariaDB" if self.subdialect == EngineSubdialect.MARIADB else "MySQL"
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}' sums floating-point values ({listed}) over a query that "
                f"reads {n_tables} table instances (a join, a subquery or a derived table over other tables): "
                f"on {engine} the full refresh runs inside the maintenance statement and a later read of the "
                f"view can use another join order, so the two floating-point results can differ in the last "
                f"bits; it cannot be exact by construction. Aggregate a single table (materialize the join "
                f"first) or accept FLOAT_REASSOCIATION_ALLOWED (relaxed, announced)."
            )

    def _plan_dependent_float_tables(self) -> int:
        """MySQL/MariaDB: the number of table instances an order-sensitive
        float aggregate reads together when it is 2 or more (its result then
        depends on the join order the plan picks), else 0."""
        if self.dialect != Dialect.MYSQL:
            return 0
        self._float_audit_nodes()
        root = getattr(self, "_float_root", None)
        if root is None:
            return 0
        scopes: List[Any] = []
        for n in self._float_audit_nodes():
            if n.order_sensitive:
                sel = n.site
                while sel is not None and not isinstance(sel, sqlglot_exp.Select):
                    sel = sel.parent
                scopes.append(sel if sel is not None else root)
        if not scopes and self._order_sensitive_float_items():
            scopes = [root]
        return max([n for n in (self._table_instances(sc, root) for sc in scopes) if n >= 2], default=0)

    def _refuse_unprovable_float_refresh_types(self) -> None:
        """Fail closed. The full refresh stores the original query's
        result, so each stored column type must equal the type the engine
        gives the original query. Types are derived from declared base-table
        columns; the single scope resolver (scope_resolver.py) proves that for
        every aggregate or window function whose value reaches a stored column.
        Anything not provable is refused, as before the refresh default: an
        argument column that is not a declared base column (expression-valued
        derived-table/CTE column, recursive CTE, window or subquery result,
        USING/NATURAL-merged column of different types, ambiguous, shadowed or
        unresolved), an aggregate nested in a derived table, CTE, LATERAL or
        subquery projection, and an argument the legacy type derivation does not
        resolve to the same declared type. Applies to the views the default newly
        accepts (see _float_guard_applies), and only offline: a live registration
        stores the engine's bound types and checks them before it commits."""
        if self.view.native_result_types:
            return
        nodes = self._float_audit_nodes()
        if not self._float_guard_applies(nodes):
            return
        problems: List[str] = []
        checked_compound: Set[int] = set()
        for n in nodes:
            if not n.reaches:
                continue
            if n.status != BASE:
                problems.append(f"{n.fn_sql}: {n.reason}")
            elif n.in_derived:
                problems.append(
                    f"{n.fn_sql}: aggregate inside a derived table, CTE, LATERAL or subquery projection "
                    f"whose result type is not provable from declared columns"
                )
            elif (
                n.final
                and isinstance(n.fn_node, (sqlglot_exp.Min, sqlglot_exp.Max))
                and n.fn_node.this is not None
                and not isinstance(n.fn_node.this, (sqlglot_exp.Column, sqlglot_exp.Star))
                and self._float_expr_family(n.fn_node.this, self._float_resolver) is None
            ):
                problems.append(
                    f"{n.fn_sql}: MIN/MAX over an expression whose result type is not provable "
                    f"(MIN/MAX keep the expression's own type, which is typed by operand heuristics)"
                )
            elif n.compound_expr is not None and id(n.compound_expr) not in checked_compound:
                checked_compound.add(id(n.compound_expr))
                why = self._float_compound_problem(n.compound_expr)
                if why:
                    problems.append(why)
        problems += self._float_projection_problems()
        if problems:
            listed = "; ".join(dict.fromkeys(problems))
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}' needs the full refresh (floating-point "
                f"aggregates), which stores the original query's result; the stored column types "
                f"cannot be proven from declared base-table columns for: {listed}. Aggregate base-table "
                f"columns directly in the outermost SELECT (or UNION ALL branches), or accept "
                f"FLOAT_REASSOCIATION_ALLOWED."
            )

    def _float_expr_family(self, e: Any, resolver: ScopeResolver) -> Optional[str]:
        """'float' or 'int' when the engine's result type of ``e`` is provably
        a binary float / an integer from the declared column types of its base
        columns alone (aggregate leaves, + - * /, COALESCE, CASE); None otherwise."""
        def combine(*fams: Optional[str]) -> Optional[str]:
            if any(f is None for f in fams):
                return None
            if "float" in fams:
                return "float"
            return "int" if all(f == "int" for f in fams) else None

        if isinstance(e, (sqlglot_exp.Paren, sqlglot_exp.Neg, sqlglot_exp.Filter)):
            return self._float_expr_family(e.this, resolver)
        if isinstance(e, sqlglot_exp.Literal):
            if e.args.get("is_string"):
                return None
            return "int" if is_unsigned_int_literal(str(e.this)) else "dec"
        if isinstance(e, sqlglot_exp.Column):
            res = resolver.resolve(e)
            if not res.ok or res.column is None:
                return None
            return numeric_type_family(norm_type(res.column.data_type), _sqlglot_dialect(self.dialect))
        if isinstance(e, sqlglot_exp.Count):
            return "int"
        if isinstance(e, (sqlglot_exp.Min, sqlglot_exp.Max)):
            return self._float_expr_family(e.this, resolver) if e.this is not None else None
        if isinstance(e, (sqlglot_exp.Sum, sqlglot_exp.Avg)) or (
            isinstance(e, sqlglot_exp.Func) and e.sql_name().upper() in self._STAT_FN_NAMES
        ):
            arg = e.this.expressions[0] if isinstance(e.this, sqlglot_exp.Distinct) and e.this.expressions else e.this
            fam = self._float_expr_family(arg, resolver) if arg is not None else None
            is_stat = e.sql_name().upper() in self._STAT_FN_NAMES
            if fam == "float" or (is_stat and self.dialect == Dialect.MYSQL and fam is not None):
                return "float"
            return None
        if isinstance(e, (sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul)):
            return combine(self._float_expr_family(e.this, resolver), self._float_expr_family(e.expression, resolver))
        if isinstance(e, sqlglot_exp.Div):
            fam = combine(self._float_expr_family(e.this, resolver), self._float_expr_family(e.expression, resolver))
            return "float" if fam == "float" else None
        if isinstance(e, (sqlglot_exp.Coalesce, sqlglot_exp.Least, sqlglot_exp.Greatest)):
            return combine(self._float_expr_family(e.this, resolver), *[self._float_expr_family(x, resolver) for x in e.expressions])
        if isinstance(e, sqlglot_exp.Case):
            branches = [i.args.get("true") for i in e.args.get("ifs") or []]
            if e.args.get("default") is not None:
                branches.append(e.args["default"])
            return combine(*[self._float_expr_family(b, resolver) if b is not None else None for b in branches]) if branches else None
        return None

    _CAST_TYPED_DTYPES = frozenset({
        sqlglot_exp.DataType.Type.DECIMAL, sqlglot_exp.DataType.Type.TINYINT, sqlglot_exp.DataType.Type.SMALLINT,
        sqlglot_exp.DataType.Type.MEDIUMINT, sqlglot_exp.DataType.Type.INT, sqlglot_exp.DataType.Type.BIGINT,
        sqlglot_exp.DataType.Type.DOUBLE, sqlglot_exp.DataType.Type.FLOAT,
    })

    def _float_resolver_expr_type(self, e: Any) -> Optional[str]:
        """Engine type of a set-operation branch expression the scope resolver
        cannot read from a declared column: an explicit ``CAST`` to a numeric
        type has that type (``CAST(1 AS DECIMAL(5,0))``); otherwise a provably
        binary-float arithmetic expression (_float_double_expr_type)."""
        if isinstance(e, sqlglot_exp.Cast) and not isinstance(e, sqlglot_exp.TryCast):
            to = e.args.get("to")
            if isinstance(to, sqlglot_exp.DataType) and to.this in self._CAST_TYPED_DTYPES:
                return norm_type(to.sql(dialect=_sqlglot_dialect(self.dialect)))
        return self._float_double_expr_type(e)

    def _float_double_expr_type(self, e: Any) -> Optional[str]:
        """The engine type of an arithmetic expression that provably yields a
        binary DOUBLE: it reads at least one DOUBLE-class base column (REAL /
        FLOAT4 excluded on PostgreSQL, whose float4 arithmetic type is not
        derived here) and combines only numeric columns and literals with
        + - * /. None otherwise (not provable)."""
        resolver: Optional[ScopeResolver] = getattr(self, "_float_resolver", None)
        if resolver is None or self._float_expr_family(e, resolver) != "float":
            return None
        if any(isinstance(n, sqlglot_exp.AggFunc) for n in e.find_all(sqlglot_exp.AggFunc)):
            return None
        for col in e.find_all(sqlglot_exp.Column):
            r = resolver.resolve(col)
            if self.dialect == Dialect.POSTGRES and r.ok and r.column is not None:
                # REAL / FLOAT4 (sqlglot's FLOAT on PostgreSQL): float4 arithmetic is not derived here
                dt = parse_data_type(norm_type(r.column.data_type), _sqlglot_dialect(self.dialect))
                if dt is not None and dt.this == sqlglot_exp.DataType.Type.FLOAT:
                    return None
        return self._float_type()

    def _float_transparent_wrapper_ok(self, expr: Any, text: str) -> bool:
        """``COALESCE(<aggregate>, <numeric literal>...)`` (or IFNULL) yields the
        aggregate's own type: accepted when the aggregate is a bare call
        (no FILTER) and the stored type of the wrapper equals the stored type
        the derivation gives the aggregate alone."""
        coalesce_node: Any = expr  # a sqlglot AST node, never SQL text
        if not isinstance(coalesce_node, sqlglot_exp.Coalesce) or coalesce_node.find(sqlglot_exp.Filter) is not None:
            return False
        head = expr.this
        while isinstance(head, sqlglot_exp.Paren):
            head = head.this
        if not isinstance(head, sqlglot_exp.AggFunc) or isinstance(head, sqlglot_exp.Count):
            return False
        for other in expr.expressions:
            if not isinstance(other, sqlglot_exp.Literal) or other.args.get("is_string"):
                return False
        sg = _sqlglot_dialect(self.dialect)
        agg_item = _parse_single_agg_expr(head.sql(dialect=sg), "", dialect=self.dialect)
        if agg_item is None or agg_item.agg_func is None:
            return False
        stored = norm_type(self._infer_expr_storage_type(SelectItem(raw_expr=text, alias="", is_aggregate=True)) or "")
        alone = norm_type(self._infer_expr_storage_type(agg_item) or "")
        def shape(t: str) -> str:
            # DECIMAL(32, 0) and DECIMAL(65, 0) hold the same exact values: compare the scale only.
            return decimal_scale_shape(t, _sqlglot_dialect(self.dialect))

        return bool(stored) and shape(stored) == shape(alone)

    def _float_compound_problem(self, expr: Any) -> Optional[str]:
        """A select item that wraps aggregates in a larger expression is typed
        by operand heuristics. Accepted only when the independent family rule
        (_float_expr_family) proves the engine's result is a binary float or an
        integer AND the stored-type derivation agrees on that family."""
        resolver: Optional[ScopeResolver] = getattr(self, "_float_resolver", None)
        sg = _sqlglot_dialect(self.dialect)
        text = expr.sql(dialect=sg)
        fam = self._float_expr_family(expr, resolver) if resolver is not None else None
        if fam is None and self._float_transparent_wrapper_ok(expr, text):
            return None
        if fam is None:
            return (
                f"{text}: aggregate inside a larger expression whose result type is not provable "
                f"(project the aggregate itself, or combine only float/integer columns)"
            )
        stored = self._infer_expr_storage_type(
            SelectItem(raw_expr=text, alias="", is_aggregate=True)
        )
        t = norm_type(stored or "")
        got = numeric_type_family(t, _sqlglot_dialect(self.dialect)) or "other"
        if got != fam:
            return f"{text}: the stored-type derivation gives {stored or '?'} but the result is a binary {fam}"
        return None

    def _float_setop_problems(self, root: Any, resolver: ScopeResolver) -> List[str]:
        """A top-level set operation stores the first branch's derived types:
        every other branch must project, at each position, the same typed
        shape (the same bare aggregate function over columns of the same
        declared types, or a column of the same declared type)."""
        if not isinstance(root, sqlglot_exp.SetOperation):
            return []
        branches: List[Any] = []

        def flatten(n: Any) -> None:
            if isinstance(n, sqlglot_exp.SetOperation):
                flatten(n.this)
                flatten(n.expression)
            elif isinstance(n, sqlglot_exp.Subquery):
                flatten(n.this)
            else:
                branches.append(n)

        flatten(root)
        sg = _sqlglot_dialect(self.dialect)

        def signature(proj: Any) -> Any:
            """The projection with every column replaced by its declared type:
            equal signatures give equal result types."""
            e = proj.this if isinstance(proj, sqlglot_exp.Alias) else proj
            while isinstance(e, sqlglot_exp.Paren):
                e = e.this
            orig = list(e.find_all(sqlglot_exp.Column))
            if not orig or isinstance(e, sqlglot_exp.Count):
                return ("count",) if isinstance(e, sqlglot_exp.Count) else None
            res = [resolver.resolve(c) for c in orig]
            if not all(r.ok and r.column is not None for r in res):
                return None
            cp = e.copy()
            for o, c, r in zip(orig, list(cp.find_all(sqlglot_exp.Column)), res):
                new = sqlglot_exp.Var(this="<" + norm_type(r.column.data_type if r.column else "") + ">")
                if c is cp:
                    cp = new
                else:
                    c.replace(new)
            return (cp.sql(dialect=sg),)

        problems: List[str] = []
        sigs: List[List[Any]] = []
        for br in branches:
            if not isinstance(br, sqlglot_exp.Select):
                return [f"{root.sql(dialect=sg)[:60]}: a set operation over a non-SELECT branch"]
            sigs.append([signature(p) for p in br.expressions])
        width = {len(x) for x in sigs}
        if len(width) != 1:
            return ["a set operation whose branches project a different number of columns"]
        for pos in range(next(iter(width))):
            col_sigs = [x[pos] for x in sigs]
            if any(sg_ is None for sg_ in col_sigs) or len(set(col_sigs)) != 1:
                name = branches[0].expressions[pos].sql(dialect=sg)[:60]
                problems.append(f"{name}: the set-operation branches do not project provably identical types at this position")
        return problems

    def _float_projection_problems(self) -> List[str]:
        """The stored column types of the outermost projection. Every column
        its items read must resolve to a declared base column; a scalar
        subquery in the projection is typed from text heuristics and is
        refused; a top-level set operation must project identical typed shapes
        in every branch; and the stored type of every item (group keys, plain
        columns, aggregates, compound expressions) must equal the type the same
        derivation gives when its columns are PROVEN to have the resolver's
        declared types (a same-named column of another table, a shadowed alias,
        a name-based lookup that picks a different table: all disagree and are
        refused)."""
        resolver: Optional[ScopeResolver] = getattr(self, "_float_resolver", None)
        root = getattr(self, "_float_root", None)
        if resolver is None or root is None:
            return []
        sg = _sqlglot_dialect(self.dialect)
        problems: List[str] = self._float_setop_problems(root, resolver)
        top: Any = root
        while isinstance(top, (sqlglot_exp.SetOperation, sqlglot_exp.Subquery)):
            top = top.this
        if not isinstance(top, sqlglot_exp.Select):
            return problems
        norm = lambda t: "".join(t.split()).lower()  # noqa: E731
        proven: Dict[str, Any] = {}
        for proj in top.expressions:
            for col in proj.find_all(sqlglot_exp.Column):
                if isinstance(col.this, sqlglot_exp.Star):
                    problems.append(f"{col.sql()}: a star in the projection")
                    continue
                res = resolver.resolve(col)
                if not res.ok or res.column is None:
                    problems.append(f"{col.sql()}: {res.reason}")
                    continue
                key = norm(col.sql(dialect=sg))
                prev = proven.get(key)
                if prev is not None and norm_type(prev.data_type) != norm_type(res.column.data_type):
                    problems.append(f"{col.sql()}: the same text names columns of different types")
                proven[key] = res.column
        if problems:
            return problems
        actual_ctx = self._float_check_ctx()  # the context that types the stored columns
        ctx = actual_ctx.with_ir()
        orig_col, orig_src = ctx._lookup_col_def, ctx._lookup_source_col_def

        def proven_col(expr: Optional[str]) -> Optional[ColumnDef]:
            return proven.get(norm(expr)) if expr and norm(expr) in proven else orig_col(expr)

        def proven_src(expr: Optional[str]) -> Optional[ColumnDef]:
            return proven.get(norm(expr)) if expr and norm(expr) in proven else orig_src(expr)

        ctx._lookup_col_def = proven_col  # pyright: ignore[reportAttributeAccessIssue]  # instance override: derive types from the resolver-proven columns
        ctx._lookup_source_col_def = proven_src  # pyright: ignore[reportAttributeAccessIssue]  # instance override: derive types from the resolver-proven columns
        for it in getattr(self, "_working_select_items", None) or self.view.select_items:
            if _projects_subquery(it.raw_expr, self.dialect) and self._infer_ast_expr_storage_type(
                _unwrap_outer_parens(it.raw_expr, dialect=self.dialect)
            ) is None:
                problems.append(
                    f"{it.raw_expr[:70]}: the type of a projected subquery is not derived by the typed-expression inference"
                )
                continue
            actual = norm_type(actual_ctx._infer_expr_storage_type(it) or "")
            expected = norm_type(ctx._infer_expr_storage_type(it) or "")
            if actual != expected:
                problems.append(
                    f"{it.raw_expr[:70]}: stored as {actual or '?'} but its declared column types give {expected or '?'}"
                )
        return problems

    def _refuse_conflicting_float_columns(self) -> None:
        """A column that several joined sources define with different types
        (USING/NATURAL-merged, ambiguous) has an engine-chosen common type no
        classification or type derivation here reproduces: refuse, under every
        maintenance mode (a first-table guess misclassified and mistyped it)."""
        bad = [n for n in self._float_audit_nodes() if n.reaches and n.status == CONFLICT]
        if bad:
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}': " + "; ".join(dict.fromkeys(f"{n.fn_sql}: {n.reason}" for n in bad))
                + ". Qualify the column with its table (t.x) or CAST it to one explicit type."
            )

    def _float_relaxed_requested(self) -> bool:
        return self.FLOAT_RELAXED_CODE in set(self.accepted_limitations)

    def _float_refresh_requested(self) -> bool:
        return self.FLOAT_REFRESH_CODE in set(self.accepted_limitations)

    def _float_refresh_required(self) -> bool:
        """Opt-in FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED (without the cheaper
        FLOAT_REASSOCIATION_ALLOWED): a view with an order-sensitive float
        aggregate is maintained by a full refresh of its original query, equal
        to a read of the live view at refresh time."""
        return (
            bool(self._order_sensitive_float_items())
            and self._float_refresh_requested()
            and not self._float_relaxed_requested()
        )

    def _float_cost_text(self) -> str:
        """Per-engine cost of the full refresh (the FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED strategy)."""
        if self.dialect == Dialect.SQLITE:
            return (
                "on SQLite, the cost of evaluating the view's query per written ROW (row triggers re-run "
                "the whole view query for every inserted, updated or deleted row); SQLite serializes "
                "writers anyway (one writer per database)."
            )
        if self.dialect == Dialect.POSTGRES:
            return (
                "on PostgreSQL, the cost of evaluating the view's query (O(source rows) for one "
                "table; a join can process the product of its inputs) per writing statement "
                "(statement-level triggers re-run the whole view query once per INSERT/UPDATE/DELETE "
                "statement); the refresh locks the whole view, so all writers of the view serialize "
                "(writers of different groups wait for each other) and under REPEATABLE READ a "
                "concurrent second writer fails with a serialization error (40001)."
            )
        return (
            f"on {'MariaDB' if self.subdialect == EngineSubdialect.MARIADB else 'MySQL'}, the cost "
            f"of evaluating the view's query per written ROW (row triggers re-run the whole view query "
            f"for every inserted, updated or deleted row); the refresh locks every row of the view, "
            f"so all writers of the view serialize and concurrent writers deadlock often (error "
            f"1213, retryable; measured with 4 single-write writers: MySQL 8.4 285/600 "
            f"transactions, MariaDB 138/600)."
        )

    def _float_exact_cast_type(self, arg: Any) -> Optional[str]:
        """The exact type a CAST remedy converts an order-sensitive float
        aggregate argument to, or None when no CAST makes the aggregate exact
        (MySQL/MariaDB compute VAR/STDDEV in DOUBLE whatever the argument)."""
        if self.dialect == Dialect.POSTGRES:
            return "NUMERIC"
        # MySQL/MariaDB: DECIMAL(M,D) of a FLOAT(M,D)/DOUBLE(M,D) column keeps its
        # declared digits; UNIX_TIMESTAMP of a whole-second TIMESTAMP is an integer;
        # otherwise 65 digits with 20 after the point.
        resolver = getattr(self, "_float_resolver", None)
        if isinstance(arg, sqlglot_exp.Anonymous) and str(arg.this).upper() == "UNIX_TIMESTAMP" and resolver is not None:
            column = arg.expressions[0].unnest() if len(arg.expressions) == 1 else None
            res = resolver.resolve(column) if isinstance(column, sqlglot_exp.Column) else None
            if res is not None and res.ok and res.column is not None and norm_type(res.column.data_type) in ("TIMESTAMP", "TIMESTAMP(0)"):
                return "SIGNED"
        if isinstance(arg, sqlglot_exp.Column) and resolver is not None:
            res = resolver.resolve(arg)
            if res.ok and res.column is not None:
                dt = parse_data_type(norm_type(res.column.data_type), _sqlglot_dialect(self.dialect))
                if dt is not None and len(dt.expressions) == 2:
                    m, d = (e.this.this if isinstance(e, sqlglot_exp.DataTypeParam) else None for e in dt.expressions)
                    if isinstance(m, str) and isinstance(d, str) and m.isdigit() and d.isdigit():
                        dd = min(int(d), 30)  # MySQL/MariaDB DECIMAL: at most 65 digits, 30 after the point
                        return f"DECIMAL({max(min(int(m), 65), dd)}, {dd})"
        return "DECIMAL(65, 20)"

    def _float_refusal_remedies(self) -> List[Dict[str, str]]:
        """Concrete remedies for the default refusal, computed on the AST: the
        two opt-in codes, and per order-sensitive float aggregate a CAST of its
        argument to an exact type (with the whole rewritten view)."""
        remedies: List[Dict[str, str]] = [
            {
                "kind": "accept_limitation", "code": self.FLOAT_REFRESH_CODE,
                "note": "full refresh of the original query: equal to a read of the live view at refresh time; "
                        "a later plan change with no write (ANALYZE, auto-analyze, planner settings, a parallel "
                        "read) can change the live view's last bits",
            },
            {
                "kind": "accept_limitation", "code": self.FLOAT_RELAXED_CODE,
                "note": "fast incremental maintenance; the float result may differ from the live view with no "
                        "fixed error bound (reassociated sums)",
            },
        ]
        if self.dialect == Dialect.SQLITE:
            # Ordered by fidelity: the schema change leaves the view as written, a CAST rewrite changes the
            # definition (maintained exactly), the opt-ins relax the guarantee.
            own = self._sqlite_float_remedies()
            return [r for r in own if r["kind"] == "schema_change"] + [
                r for r in own if r["kind"] != "schema_change"
            ] + remedies
        sg = _sqlglot_dialect(self.dialect)
        if not self._remedy_text_is_the_definition():
            return remedies  # the definition was rewritten (inlined views, flattened derived tables)
        try:
            root = parse_sql_ast(self._remedy_select_sql(), dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return remedies
        sensitive_ids = {id(n.fn_node) for n in self._float_audit_nodes() if n.order_sensitive}
        audit_root = getattr(self, "_float_root", None)
        if audit_root is None:
            return remedies
        # The same text parsed twice has the same shape: map flagged calls by
        # their depth-first position, never by text (an exact SUM(x) elsewhere
        # in the query must not be rewritten).
        flagged = {
            i for i, n in enumerate(audit_root.find_all(sqlglot_exp.Func, bfs=False)) if id(n) in sensitive_ids
        }
        calls = list(root.find_all(sqlglot_exp.Func, bfs=False))
        rewrites: List[Dict[str, str]] = []
        left_out: List[str] = []
        for i in sorted(flagged):
            if i >= len(calls):
                return remedies
            fn = calls[i]
            if not (isinstance(fn, (sqlglot_exp.Sum, sqlglot_exp.Avg)) or fn.sql_name().upper() in self._STAT_FN_NAMES):
                left_out.append(fn.sql(dialect=sg))
                continue
            holder: Any = fn
            arg = fn.this
            if isinstance(arg, sqlglot_exp.Distinct) and arg.expressions:
                holder, arg = arg, arg.expressions[0]
            if arg is None or isinstance(arg, sqlglot_exp.Cast):
                left_out.append(fn.sql(dialect=sg))
                continue
            is_stat = fn.sql_name().upper() in self._STAT_FN_NAMES
            target_type = None if (is_stat and self.dialect == Dialect.MYSQL) else self._float_exact_cast_type(arg)
            if target_type is None:
                left_out.append(fn.sql(dialect=sg))
                continue
            target = fn.sql(dialect=sg)
            cast = sqlglot_exp.Cast(this=arg.copy(), to=sqlglot_exp.DataType.build(target_type, dialect=sg))
            if holder is fn:
                fn.set("this", cast)
            else:
                holder.set("expressions", [cast, *holder.expressions[1:]])
            rewrites.append({
                "kind": "rewrite", "target": target, "replacement": fn.sql(dialect=sg),
                "note": f"exact {target_type} arithmetic, maintained exactly; it changes the column's result "
                        f"type and its values (the float is rounded to the decimal), so it is your choice",
            })
        self._attach_view_sql(rewrites, root.sql(dialect=sg), left_out)
        return remedies + rewrites

    def _remedy_text_is_the_definition(self) -> bool:
        """Rewrites are computed on raw_select_sql; offered only when that is
        the user's own definition (no inlined view or flattened derived table,
        whose rewrite would also change names and quoting)."""
        raw_view = getattr(self, "raw_view", None)
        original = getattr(self.view, "original_select_sql", None) or (
            raw_view.raw_select_sql if raw_view is not None else None
        )
        if not original:
            return True
        original = _spell_sqlite_in_relation(original, self.dialect)  # as the planner reads it
        try:
            bound = dict(self.ir.bound_sources)
            if bound:
                # The view's reads were schema-qualified for generated code only.
                original = qualify_pg_query(original, bound)
            a = parse_sql_ast(original, dialect=self.dialect).sql(dialect=_sqlglot_dialect(self.dialect))
            b = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect).sql(dialect=_sqlglot_dialect(self.dialect))
        except sqlglot.errors.SqlglotError:
            return False
        return a == b

    def _remedy_select_sql(self) -> str:
        """The text a suggested rewrite edits: the definition as written (its
        source reads unqualified), which `_remedy_text_is_the_definition` found
        to be the view's query."""
        if self.ir.bound_sources and self.view.original_select_sql:
            return self.view.original_select_sql
        return self.view.raw_select_sql

    @staticmethod
    def _attach_view_sql(rewrites: List[Dict[str, str]], view_sql: str, left_out: List[str]) -> None:
        """The whole rewritten view, only when it rewrites every offending
        call; otherwise each note says which calls still need an opt-in."""
        for r in rewrites:
            if left_out:
                r["note"] += (
                    f"; the view as a whole stays refused because of {', '.join(dict.fromkeys(left_out))} "
                    f"(no exact rewrite: needs an opt-in)"
                )
            else:
                r["view_sql"] = view_sql

    def _sqlite_float_remedies(self) -> List[Dict[str, str]]:
        """SQLite remedies per offending SUM/AVG/TOTAL, computed on the AST: a
        CAST to INTEGER (provably integer: exact), a scaled-integer form for
        fractional data, and declaring the column STRICT INTEGER."""
        nodes = self._sqlite_float_nodes()
        out: List[Dict[str, str]] = []
        audit_root = getattr(self, "_sqlite_float_root", None)
        if not nodes or audit_root is None or not self._remedy_text_is_the_definition():
            return out
        ids = {id(fn) for _, fn in nodes}
        flagged = [i for i, n in enumerate(audit_root.find_all(sqlglot_exp.Func, bfs=False)) if id(n) in ids]
        for kind in ("rewrite", "rewrite_scaled"):
            try:
                root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return out
            calls = list(root.find_all(sqlglot_exp.Func, bfs=False))
            texts: List[Tuple[str, str]] = []
            left_out: List[str] = []
            for i in flagged:
                if i >= len(calls):
                    return out
                fn = calls[i]
                target = fn.sql(dialect="sqlite")
                name = (fn.name if isinstance(fn, sqlglot_exp.Anonymous) else fn.sql_name()).upper()
                if name not in self._SQLITE_SUM_FN_NAMES:
                    left_out.append(target)  # VAR/STDDEV: computed in floating point whatever the argument
                    continue
                anon = isinstance(fn, sqlglot_exp.Anonymous)
                holder: Any = fn
                arg: Any = fn.expressions[0] if anon else fn.this
                if isinstance(arg, sqlglot_exp.Distinct):
                    holder, arg = arg, arg.expressions[0]
                if kind == "rewrite":
                    new_arg: Any = sqlglot_exp.Cast(this=arg.copy(), to=sqlglot_exp.DataType.build("INTEGER"))
                else:
                    new_arg = sqlglot_exp.Cast(
                        this=sqlglot_exp.Anonymous(this="ROUND", expressions=[
                            sqlglot_exp.Mul(this=sqlglot_exp.Paren(this=arg.copy()), expression=sqlglot_exp.Literal.number(100))
                        ]),
                        to=sqlglot_exp.DataType.build("INTEGER"),
                    )
                if holder is fn and anon:
                    fn.set("expressions", [new_arg, *fn.expressions[1:]])
                elif holder is fn:
                    fn.set("this", new_arg)
                else:
                    holder.set("expressions", [new_arg, *holder.expressions[1:]])
                site: Any = fn
                if kind == "rewrite_scaled":
                    while isinstance(site.parent, (sqlglot_exp.Filter, sqlglot_exp.Window)):
                        site = site.parent  # scale the whole FILTER / OVER call
                    scaled = sqlglot_exp.Paren(this=sqlglot_exp.Div(
                        this=site.copy(), expression=sqlglot_exp.Literal.number("100.0"), typed=True))
                    site.replace(scaled)
                    site = scaled
                texts.append((target, site.sql(dialect="sqlite")))
            sql = root.sql(dialect="sqlite")
            batch: List[Dict[str, str]] = []
            for target, replacement in texts:
                note = (
                    "exact integer arithmetic, maintained exactly; it truncates fractional values (and "
                    "converts TEXT the SQLite way), so it is for integral data and is your choice"
                    if kind == "rewrite" else
                    "exact scaled-integer arithmetic (here 2 decimals: the scale is your choice); it rounds "
                    "each value to the scale and changes the result, so it is your choice"
                )
                batch.append({"kind": "rewrite", "target": target, "replacement": replacement, "note": note})
            self._attach_view_sql(batch, sql, left_out)
            out += batch
        root = getattr(self, "_sqlite_float_root", None)
        # One remedy for the whole view: a schema change that leaves any flagged call unproven would be refused
        # in turn, so it is printed only when it covers every call (a bare column of a base table each).
        declare: Dict[str, List[str]] = {}
        for _, fn in nodes:
            arg = fn.expressions[0] if isinstance(fn, sqlglot_exp.Anonymous) and fn.expressions else fn.this
            if isinstance(arg, sqlglot_exp.Distinct):
                arg = arg.expressions[0] if arg.expressions else None
            ts = self._sqlite_column_table(arg, root) if isinstance(arg, sqlglot_exp.Column) and root is not None else None
            if ts is None or not self._sqlite_sum_call(fn):
                return out
            columns = declare.setdefault(ts.name, [])
            if arg.name not in columns:
                columns.append(arg.name)
        out.append({
            "kind": "schema_change", "target": ", ".join(dict.fromkeys(sql for sql, _ in nodes)),
            "replacement": "; ".join(
                f"declare table {t} STRICT with column{'s' if len(c) > 1 else ''} {', '.join(c)} INTEGER"
                for t, c in declare.items()
            ),
            "note": "a schema change you choose: STRICT INTEGER rejects non-integer values, "
                    "and the aggregate is then exact under the default",
        })
        return out

    def _sqlite_sum_call(self, fn: Any) -> bool:
        """Whether ``fn`` is a SUM/AVG/TOTAL call (not a floating-point variance or deviation)."""
        name = (fn.name if isinstance(fn, sqlglot_exp.Anonymous) else fn.sql_name()).upper()
        return name in self._SQLITE_SUM_FN_NAMES

    def _refuse_plan_dependent_float_by_default(self) -> None:
        """Default: an order-sensitive floating-point aggregate is refused. Its
        live result depends on the order the plan reads the rows, and the plan
        can change with no write (ANALYZE or auto-analyze, planner settings, a
        parallel read), so no strategy keeps the view equal to every read of
        the live view. Two announced per-code opt-ins remain, plus computed
        CAST rewrites."""
        items = self._order_sensitive_float_items()
        if not items or self._float_relaxed_requested() or self._float_refresh_requested():
            return
        from .diagnostics import FLOAT_PLAN_DEPENDENT_REFUSED, DiagnosedRefusal, Diagnostic, DiagnosticSeverity, Strategy

        exprs = tuple(dict.fromkeys(e for _, e in items))
        engine = (
            "PostgreSQL" if self.dialect == Dialect.POSTGRES
            else "SQLite" if self.dialect == Dialect.SQLITE
            else ("MariaDB" if self.subdialect == EngineSubdialect.MARIADB else "MySQL")
        )
        accumulated = (
            "accumulate(s) floating-point values" if self.dialect != Dialect.SQLITE else
            "may accumulate floating-point values (SQLite cannot prove the argument is always an integer: a column "
            "of a table that is not STRICT is not type-enforced, and arithmetic or REAL values are not exact; "
            "declaring the table STRICT with an INTEGER column is the first remedy)"
        )
        message = (
            f"View '{self.logical_view_name}' refused: {', '.join(exprs)} {accumulated}, "
            f"and the live view's result depends on the order its plan reads the rows (floating-point addition "
            f"is not associative: 1e16 + 1.5 - 1e16 is 2.0 or 1.5). On {engine} that plan can change with no "
            f"write (ANALYZE or auto-analyze statistics, planner settings, a parallel read), changing the live "
            f"view's last bits, so no maintenance strategy can keep the view equal to every read of the live "
            f"view. Cost of the full-refresh opt-in: {self._float_cost_text()} The reassociation opt-in keeps "
            f"fast incremental maintenance. ignore_limitations does not lift this refusal."
        )
        diag = Diagnostic(
            code=FLOAT_PLAN_DEPENDENT_REFUSED, severity=DiagnosticSeverity.WARNING,
            view=self.logical_view_name, strategy=Strategy.REFUSED,
            columns=tuple(c for c, _ in items if c), expressions=exprs, message=message,
            details={"dialect": self.dialect.value, "cost": self._float_cost_text()},
            remedies=tuple(self._float_refusal_remedies()),
        )
        raise DiagnosedRefusal(diag)

    def _order_sensitive_shape_limitations(
        self, strategy: MaintenanceStrategy, alg_mode: str
    ) -> List[TransparencyLimitation]:
        """Limitations of the RELAXED mode for floating-point order-sensitive
        aggregates on PostgreSQL/MySQL/MariaDB.

        By default such a view is refused (_refuse_plan_dependent_float_by_default).
        FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED selects a full refresh of its
        original query (see _float_refresh_required and
        _float_strategy_diagnostics), recorded as that limitation. Only with the
        explicit per-code opt-in FLOAT_REASSOCIATION_ALLOWED does the planner
        use incremental maintenance whose float result may differ from the
        original view with no fixed error bound (the original view accumulates in
        its plan's row order); shapes whose incremental maintenance is not
        the race-free post-lock recompute also need
        ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE."""
        items = self._order_sensitive_float_items()
        if not items or not (self._float_relaxed_requested() or self._float_refresh_requested()):
            return []
        listed = ", ".join(dict.fromkeys(e for _, e in items))
        if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
            plan_tables = self._plan_dependent_float_tables() if self._float_relaxed_requested() else 0
            if not plan_tables:
                # Full refresh: equal to a read of the live view at refresh time.
                code = self.FLOAT_RELAXED_CODE if self._float_relaxed_requested() else self.FLOAT_REFRESH_CODE
                return [
                    TransparencyLimitation(
                        code=code,
                        severity=LimitationSeverity.BLOCKER,
                        dialect=self.dialect,
                        affected_object=self.logical_view_name,
                        description=(
                            f"Relaxed result allowed for {listed}: full refresh of the original query on a "
                            f"BEST-EFFORT basis, equal to a read of the live view at refresh time; a later plan change with no write "
                            f"(ANALYZE or auto-analyze, planner settings, a parallel read) can change the live "
                            f"view's floating-point result in the last bits until the next write."
                        ),
                        mitigation=f"Remove {code} to have the view refused, or CAST the argument to an exact type.",
                    )
                ]
            # MySQL/MariaDB full refresh over 2+ table instances: relaxed (the
            # refresh opt-in refuses it), so the accepted code is recorded.
            return [
                TransparencyLimitation(
                    code=self.FLOAT_RELAXED_CODE,
                    severity=LimitationSeverity.BLOCKER,
                    dialect=self.dialect,
                    affected_object=self.logical_view_name,
                    description=(
                        f"Relaxed result allowed for {listed}: full refresh over {plan_tables} table instances on a BEST-EFFORT "
                        f"basis; a "
                        f"later read of the view can use another join order, so the floating-point result may differ "
                        f"from the original view in the last bits (no fixed error bound)."
                    ),
                    mitigation="Remove FLOAT_REASSOCIATION_ALLOWED (the default refuses this view) or aggregate a single table.",
                )
            ]
        lims: List[TransparencyLimitation] = []
        recomputed = strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and (
            alg_mode == "single" or (alg_mode == "union_all_agg" and self.dialect == Dialect.POSTGRES)
        )
        if not recomputed and self.dialect != Dialect.SQLITE:
            # (SQLite keeps master's maintenance unchanged: its single-writer
            # database needs no lock-then-recompute protocol.)
            lims.append(
                TransparencyLimitation(
                    code="ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE",
                    severity=LimitationSeverity.BLOCKER,
                    dialect=self.dialect,
                    affected_object=self.logical_view_name,
                    description=(
                        f"Relaxed mode: aggregate(s) {listed} in a {strategy.value}/{alg_mode} view are "
                        f"maintained by folding deltas or by re-evaluating the group without the "
                        f"lock-then-recompute protocol of single-table views: rounding can accumulate "
                        f"across writes (not only in the last digits) and concurrent writers are not "
                        f"verified to be serialized, until repair_view()."
                    ),
                    mitigation=(
                        "Aggregate an exact type (CAST), accept FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED instead, "
                        "or accept the code explicitly."
                    ),
                )
            )
        order = (
            "sequential-scan (ctid) order" if self.dialect == Dialect.POSTGRES
            else "the native aggregate's row order" if self.dialect == Dialect.SQLITE
            else "primary-key order"
        )
        return lims + [
            TransparencyLimitation(
                code=self.FLOAT_RELAXED_CODE,
                severity=LimitationSeverity.BLOCKER,
                dialect=self.dialect,
                affected_object=self.logical_view_name,
                description=(
                    f"Relaxed result allowed for {listed}: maintained incrementally on a BEST-EFFORT basis (race-free native "
                    f"recompute in {order} where available); the floating-point result may differ from "
                    f"the original view, with no fixed error bound (1e16 + 1.5 - 1e16: 2.0 vs 1.5), because the original view accumulates in its "
                    f"plan's row order."
                ),
                mitigation="Remove FLOAT_REASSOCIATION_ALLOWED (the default refuses this view) or CAST the argument to an exact type.",
            )
        ]

    def _float_strategy_diagnostics(self, strategy: MaintenanceStrategy, alg_mode: str) -> List[Any]:
        """Diagnostics for floating-point order-sensitive aggregates (see
        matview.diagnostics): which strategy is in effect, why, its cost and
        how to change it."""
        from .diagnostics import (
            FLOAT_RELAXED_MAINTENANCE,
            FLOAT_RELAXED_REFRESH,
            Diagnostic,
            DiagnosticSeverity,
            Strategy,
            relaxed_message,
        )

        items = self._order_sensitive_float_items()
        if not items:
            return []
        cols = tuple(c for c, _ in items if c)
        exprs = tuple(dict.fromkeys(e for _, e in items))
        cost = self._float_cost_text()
        plan_tables = (
            self._plan_dependent_float_tables()
            if self._float_relaxed_requested() and strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC
            else 0
        )
        if plan_tables:
            # Relaxed route that still re-runs the query: the refresh opt-in
            # refuses it on MySQL/MariaDB (plan-dependent float order), so the
            # opt-in result is relaxed, not exact, and must be announced so.
            engine = "MariaDB" if self.subdialect == EngineSubdialect.MARIADB else "MySQL"
            msg = relaxed_message(
                Strategy.FULL_REFRESH,
                f"{', '.join(exprs)} sum(s) floating-point values over {plan_tables} table instances read together; "
                f"on {engine} the refresh runs inside the maintenance statement and a later read of the view can use "
                f"another join order, so the floating-point result may differ from the live view in the last bits "
                f"(no fixed error bound). Cost: {cost}",
                "remove FLOAT_REASSOCIATION_ALLOWED to have the view refused (the default), or CAST the argument "
                "to an exact type.",
            )
            return [Diagnostic(
                code=FLOAT_RELAXED_MAINTENANCE, severity=DiagnosticSeverity.WARNING,
                view=self.logical_view_name, strategy=Strategy.FULL_REFRESH, columns=cols, expressions=exprs,
                message=msg, details={"dialect": self.dialect.value, "cost": cost, "table_instances": plan_tables},
            )]
        if self._float_relaxed_requested() and strategy != MaintenanceStrategy.ATOMIC_QUERY_SYNC:
            if strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and alg_mode in ("single", "union_all_agg"):
                strat = Strategy.ALGEBRAIC_DELTA_NATIVE_RECOMPUTE
            elif strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA:
                strat = Strategy.GROUP_SCOPED_RECOMPUTE
            else:
                strat = Strategy.ALGEBRAIC_DELTA
            msg = relaxed_message(
                strat,
                "the floating-point result may differ from the live view with no fixed error bound (it is "
                "accumulated in another row order than the original view's plan).",
                "remove FLOAT_REASSOCIATION_ALLOWED from accept_limitations / --accept-limitation.",
            )
            return [Diagnostic(
                code=FLOAT_RELAXED_MAINTENANCE, severity=DiagnosticSeverity.WARNING,
                view=self.logical_view_name, strategy=strat, columns=cols, expressions=exprs, message=msg,
                details={"dialect": self.dialect.value},
            )]
        code = self.FLOAT_RELAXED_CODE if self._float_relaxed_requested() else self.FLOAT_REFRESH_CODE
        msg = relaxed_message(
            Strategy.FULL_REFRESH,
            f"{', '.join(exprs)} accumulate(s) in floating point and the live view's result depends on the order "
            f"its plan reads the rows. The view equals a read of the live view at refresh time (every write "
            f"re-runs the original query); a later plan change with no write (ANALYZE or auto-analyze, planner "
            f"settings, a parallel read) can change the live view's last bits until the next write. Cost: {cost}",
            f"remove {code} to have the view refused (the default), or CAST the argument to an exact type "
            f"(NUMERIC/DECIMAL: exact maintenance, a different result type).",
        )
        return [Diagnostic(
            code=FLOAT_RELAXED_REFRESH, severity=DiagnosticSeverity.WARNING,
            view=self.logical_view_name, strategy=Strategy.FULL_REFRESH, columns=cols, expressions=exprs,
            message=msg, details={"dialect": self.dialect.value, "cost": cost, "accepted": code},
        )]

    def _mysql_unindexed_group_recompute(self) -> Optional[Tuple[List[SelectItem], List[str], List[str]]]:
        """MySQL/MariaDB: the race-free recompute of the aggregates that are not folded is a locking read of the
        group's base rows. Without an index whose leading columns are the group-key columns InnoDB scans and
        share-locks the whole table under REPEATABLE READ, and concurrent writers of different groups deadlock
        constantly (measured, MySQL 9.7 / MariaDB 10.11, 4 writers on 6 groups: 135 / 28 of 600 single-statement
        transactions rolled back with 1213, vs 1 / 0 with the index).

        ``(the recomputed items, the GROUP BY expressions, the plain group columns)`` of a view whose triggers
        would run such a recompute without such an index, else None. The plain columns are empty when a GROUP BY
        expression is not a plain column of the table (no index can lead with it)."""
        if self.dialect != Dialect.MYSQL:
            return None
        grp_exprs = list(self._effective_group_by_exprs)
        if not grp_exprs:
            return None
        try:
            items = self._pgmy_native_recompute_items()
        except Exception:
            items = []
        if not items:
            return None
        schema = self.primary_schema
        group_cols: List[str] = []
        for g in grp_exprs:
            if not self._is_simple_col_ref(g):
                group_cols = []
                break
            group_cols.append(self._col_def(g).name.lower())
        if schema is not None and group_cols:
            want = set(group_cols)
            candidates = [list(schema.effective_pk_columns())] + [list(idx.columns) for idx in schema.indexes if not idx.where_clause]
            for cols in candidates:
                lead = [_strip_outer_ident_quotes(str(c)).lower() for c in cols[: len(want)]]
                if len(lead) == len(want) and set(lead) == want:
                    return None
        return items, grp_exprs, group_cols

    def _mysql_group_index_limitations(
        self, strategy: MaintenanceStrategy, alg_mode: str
    ) -> List[TransparencyLimitation]:
        """MySQL/MariaDB: the unindexed per-group locking recompute (see ``_mysql_unindexed_group_recompute``) is
        the opt-in ``MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX``. Without it the view takes the announced full
        refresh instead (``_mysql_group_index_full_refresh_fallback``), so this limitation is reported only for
        a view that keeps the recompute, which is when its writers accepted the deadlocks."""
        if strategy != MaintenanceStrategy.ALGEBRAIC_DELTA or alg_mode != "single":
            return []
        found = self._mysql_unindexed_group_recompute()
        if found is None:
            return []
        items, grp_exprs, _ = found
        listed = ", ".join(it.raw_expr for it in items)
        return [
            TransparencyLimitation(
                code="MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX",
                severity=LimitationSeverity.BLOCKER,
                dialect=self.dialect,
                affected_object=self.logical_view_name,
                description=(
                    f"Aggregate(s) {listed} are recomputed per group with a locking read; without an index "
                    f"whose leading columns are the GROUP BY columns ({', '.join(grp_exprs)}) InnoDB "
                    f"share-locks the whole table and concurrent writers deadlock."
                ),
                mitigation=(
                    "Create an index on the base table's GROUP BY columns (see "
                    "plan.recommended_base_indexes), group by plain columns, or aggregate an exact type."
                ),
            )
        ]

    def _enforce_limitations(self, limitations: Optional[Sequence[TransparencyLimitation]] = None) -> None:
        """Refuse unless every limitation is overridden.

        Codes in PER_CODE_OPT_IN_LIMITATIONS are only overridden by naming
        them in ``accept_limitations``; the global ``ignore_limitations``
        does not cover them (on MySQL/MariaDB every view already needs it for
        MYSQL_NO_TRUNCATE_TRIGGER, so it cannot express consent to a weaker
        result contract). Other codes are overridden by either."""
        lims = list(self.limitations if limitations is None else limitations)
        if not lims:
            return
        accepted = set(self.accepted_limitations)
        unaccepted = [
            l for l in lims
            if l.code not in accepted
            and (l.code in PER_CODE_OPT_IN_LIMITATIONS or not self.ignore_limitations)
        ]
        if unaccepted:
            raise EngineLimitationError(self.logical_view_name, self.dialect, unaccepted)
        summary = "; ".join(f"[{l.code}] {l.description}" for l in lims)
        how = []
        if any(l.code in accepted for l in lims):
            how.append("accept_limitations")
        if any(l.code not in accepted for l in lims):
            how.append("--ignore-limitations")
        warnings.warn(
            f"Proceeding with materialized view '{self.logical_view_name}' on '{self.dialect.value}' "
            f"with {' and '.join(how)}: {summary}",
            EngineLimitationWarning,
            stacklevel=2,
        )

    def _try_expand_select_star(self, v: ViewSpec) -> ViewSpec:
        """
        Expands `SELECT *` or `SELECT alias.*` on single-table views into explicit schema columns
        so `SELECT * FROM t [WHERE ...]` and `SELECT DISTINCT * FROM t [WHERE ...]` compile with
        Tier 1 O(1) ALGEBRAIC_DELTA maintenance instead of falling back to Tier 3.
        """
        if (
            self.primary_schema is None
            or len(v.joins) != 1
            or len(v.referenced_tables) != 1
            or v.has_cte
            or v.has_compound_set_op
            or v.has_subquery_in_from
            or v.has_window_func
            or v.has_distinct_on
            or v.has_limit_or_order
        ):
            return v
        base_alias = v.joins[0].alias.lower() if v.joins else v.base_table.lower()
        base_name = v.base_table.lower()

        def _is_base_star(raw_expr: str) -> bool:
            rs = raw_expr.strip()
            if rs == "*":
                return True
            if rs.endswith(".*"):
                prefix = _strip_outer_ident_quotes(rs[:-2].strip()).lower()
                return prefix in (base_alias, base_name)
            return False

        has_star = any(_is_base_star(it.raw_expr) for it in v.select_items)
        if not has_star:
            return v
        expanded: List[SelectItem] = []
        for it in v.select_items:
            if _is_base_star(it.raw_expr):
                for c_def in self.primary_schema.star_columns():
                    expanded.append(
                        SelectItem(
                            raw_expr=self._q(c_def.name),
                            alias=c_def.name,
                            is_aggregate=False,
                            source_col=c_def.name,
                        )
                    )
            else:
                expanded.append(it)
        sel_str = ", ".join(f"{it.raw_expr} AS {self._q(it.alias)}" for it in expanded)
        dist_kw = "DISTINCT " if v.has_top_level_distinct else ""
        from_j = v.joins[0]
        from_str = (
            f"{self._q_source(from_j.table_name)} AS {self._q(from_j.alias)}"
            if from_j.alias and from_j.alias.lower() != from_j.table_name.lower()
            else self._q_source(from_j.table_name)
        )
        rebuilt_sql = f"SELECT {dist_kw}{sel_str} FROM {from_str}"
        if v.where_clause:
            rebuilt_sql += f" WHERE {v.where_clause}"
        if v.group_by_cols:
            rebuilt_sql += f" GROUP BY {', '.join(v.group_by_cols)}"
        if v.having_clause:
            rebuilt_sql += f" HAVING {v.having_clause}"
        # SQLite expands ``*`` at every read of the original view (PostgreSQL and MySQL/MariaDB freeze the
        # columns when the view is created), so the definition kept for a rebuild stays as written there.
        original_select_sql = (
            (v.original_select_sql or v.raw_select_sql) if self.dialect == Dialect.SQLITE else v.original_select_sql
        )
        return ViewSpec(
            view_name=v.view_name,
            raw_select_sql=rebuilt_sql,
            base_table=v.base_table,
            joins=v.joins,
            referenced_tables=v.referenced_tables,
            select_items=tuple(expanded),
            where_clause=v.where_clause,
            group_by_cols=v.group_by_cols,
            having_clause=v.having_clause,
            has_cte=v.has_cte,
            has_window_func=v.has_window_func,
            has_compound_set_op=v.has_compound_set_op,
            has_top_level_distinct=v.has_top_level_distinct,
            has_limit_or_order=v.has_limit_or_order,
            has_subquery_in_from=v.has_subquery_in_from,
            user_indexes=v.user_indexes,
            additional_views=v.additional_views,
            original_select_sql=original_select_sql,
            referenced_plain_views=v.referenced_plain_views,
            native_aggregates=v.native_aggregates,
            native_scalar_types=v.native_scalar_types,
            native_result_types=v.native_result_types,
            sqlite_result_columns=v.sqlite_result_columns,
            unclassified_functions=v.unclassified_functions,
            functions_classified=v.functions_classified,
            sqlite_builtin_functions=v.sqlite_builtin_functions,
            engine_tables=v.engine_tables,
            engine_read_columns=v.engine_read_columns,
            engine_functions=v.engine_functions,
            dependency_mismatch=v.dependency_mismatch,
            code_search_path=v.code_search_path,
            session_pins=v.session_pins,
            strict_dml=v.strict_dml,
        )

    def _try_unwrap_simple_cte_or_derived_view(self, v: ViewSpec, _depth: int = 0) -> ViewSpec:
        """
        Unwraps a non-recursive single-CTE or derived subquery over a single base table
        (including linearly chained flat plain views) when the inner query is a flat
        projection/filter (no inner GROUP BY, aggregates, DISTINCT, window functions,
        set ops, or LIMIT) so the outer query can use Tier 1 O(1) algebraic maintenance.
        """
        if _depth >= 16 or v.has_window_func or v.has_compound_set_op or v.has_distinct_on or v.has_limit_or_order:
            return v
        if set_returning_functions(v, self.dialect):
            # The inner projection is not "flat": a set-returning call changes
            # the row count, which the outer aggregate counts.
            return v

        inner_sql: Optional[str] = None
        cte_or_sub_alias: Optional[str] = None
        outer_sql: Optional[str] = None
        inner_ast_node: Optional[sqlglot_exp.Expr] = None

        try:
            q_ast = parse_sql_ast(v.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return v
        if not isinstance(q_ast, sqlglot_exp.Select):
            return v

        sg_d = _sqlglot_dialect(self.dialect)
        alias_col_names: Optional[List[str]] = None
        if v.has_cte:
            with_node = q_ast.args.get("with_") or q_ast.args.get("with")
            if not isinstance(with_node, sqlglot_exp.With) or bool(with_node.args.get("recursive")) or len(with_node.expressions) != 1:
                return v
            cte_node = with_node.expressions[0]
            if not isinstance(cte_node, sqlglot_exp.CTE) or not isinstance(cte_node.this, sqlglot_exp.Expr):
                return v
            cte_alias_node = cte_node.args.get("alias")
            if isinstance(cte_alias_node, sqlglot_exp.TableAlias) and cte_alias_node.columns:
                alias_col_names = [
                    c.name for c in cte_alias_node.columns if isinstance(c, sqlglot_exp.Identifier) and c.name
                ]
                if len(alias_col_names) != len(cte_alias_node.columns):
                    return v
            inner_ast_node = cte_node.this
            inner_sql = _extract_verbatim_cte_or_subquery_sql(v.raw_select_sql, True, dialect=self.dialect) or cte_node.this.sql(sg_d).strip()
            cte_or_sub_alias = cte_node.alias
            _, outer_sql, _ = _extract_cte_names_and_strip_with(v.raw_select_sql, dialect=self.dialect)
        elif v.has_subquery_in_from and len(v.joins) == 1:
            from_node = q_ast.args.get("from_") or q_ast.args.get("from")
            if not isinstance(from_node, sqlglot_exp.From) or not isinstance(from_node.this, sqlglot_exp.Subquery):
                return v
            sub_node = from_node.this
            sub_alias_node = sub_node.args.get("alias")
            if isinstance(sub_alias_node, sqlglot_exp.TableAlias) and sub_alias_node.columns:
                alias_col_names = [
                    c.name for c in sub_alias_node.columns if isinstance(c, sqlglot_exp.Identifier) and c.name
                ]
                if len(alias_col_names) != len(sub_alias_node.columns):
                    return v
            if not isinstance(sub_node.this, sqlglot_exp.Expr):
                return v
            inner_ast_node = sub_node.this
            inner_sql = _extract_verbatim_cte_or_subquery_sql(v.raw_select_sql, False, dialect=self.dialect) or sub_node.this.sql(sg_d).strip()
            cte_or_sub_alias = sub_node.alias or "__mv_sub"
            outer_sql = v.raw_select_sql
        else:
            return v

        if not inner_sql or not outer_sql or inner_ast_node is None:
            return v
        # Bail out if outer query references additional tables or contains any nested
        # subquery outside the single CTE / FROM derived table being unwrapped.
        if len(v.referenced_tables) != 1:
            return v

        def _within_inner(node: sqlglot_exp.Expr) -> bool:
            cur: Optional[sqlglot_exp.Expr] = node
            while cur is not None:
                if cur is inner_ast_node:
                    return True
                cur = cur.parent
            return False

        for sel_node in q_ast.find_all(sqlglot_exp.Select):
            if sel_node is not q_ast and not _within_inner(sel_node):
                return v

        try:
            inner_spec = _parse_single_create_view_stmt(
                f"CREATE VIEW __inner_tmp AS {inner_sql}",
                known_tables=set(self._schemas_lower.keys()),
                dialect=self.dialect,
            )
        except Exception:
            return v

        # Recursively unwrap linearly chained flat derived views (e.g. pv2 -> pv1 -> base).
        if inner_spec.has_cte or inner_spec.has_subquery_in_from:
            inner_spec = self._try_unwrap_simple_cte_or_derived_view(inner_spec, _depth=_depth + 1)

        try:
            inner_ast_check = parse_sql_ast(inner_spec.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return v
        if not isinstance(inner_ast_check, sqlglot_exp.Select) or any(
            inner_ast_check.args.get(k) for k in ("group", "having", "order", "limit", "offset")
        ):
            return v
        if len(list(inner_ast_check.find_all(sqlglot_exp.Select))) != 1:
            return v
        inner_from = inner_ast_check.args.get("from_") or inner_ast_check.args.get("from")
        if isinstance(inner_from, sqlglot_exp.From) and isinstance(inner_from.this, sqlglot_exp.Table):
            inner_t = inner_from.this
            # A schema this compilation bound the table to (PostgreSQL,
            # `name_binding`) is kept by the rebuilt query (`_q_source`); a
            # qualifier written in the view is not, so such views stay as they are.
            bound_here = (relation_name(inner_t.this, self.dialect), inner_t.db) in set(self.ir.bound_sources)
            if (inner_t.db and not bound_here) or inner_t.catalog:
                return v

        if (
            inner_spec.has_cte
            or inner_spec.has_window_func
            or inner_spec.has_compound_set_op
            or inner_spec.has_top_level_distinct
            or inner_spec.has_distinct_on
            or inner_spec.has_limit_or_order
            or inner_spec.has_subquery_in_from
            or len(inner_spec.joins) != 1
            or len(inner_spec.referenced_tables) != 1
            or inner_spec.group_by_cols
            or any(it.is_aggregate for it in inner_spec.select_items)
        ):
            return v

        if len(v.joins) != 1:
            return v

        inner_base = inner_spec.joins[0].table_name
        if inner_base.lower() not in self._schemas_lower:
            return v

        # Build column substitution map: alias -> raw_expr (with inner table alias stripped
        # via SQL tokenization so string literals like `'t.A'` are never modified).
        inner_alias = inner_spec.joins[0].alias

        def _strip_inner_alias(frag: str) -> str:
            toks_f = _tokenize_sql(frag, read=sg_d)
            if not toks_f:
                return frag
            pieces: List[str] = []
            cur_pos = 0
            idx_t = 0
            n_t = len(toks_f)
            al_low = inner_alias.lower()
            while idx_t < n_t:
                tk_t = toks_f[idx_t]
                if (
                    tk_t.token_type in (SQLGlotTokenType.VAR, SQLGlotTokenType.IDENTIFIER)
                    and tk_t.text.lower() == al_low
                    and (idx_t == 0 or toks_f[idx_t - 1].token_type != SQLGlotTokenType.DOT)
                    and idx_t + 2 < n_t
                    and toks_f[idx_t + 1].token_type == SQLGlotTokenType.DOT
                    and _is_word_or_ident_token(toks_f[idx_t + 2])
                ):
                    if tk_t.start > cur_pos:
                        pieces.append(frag[cur_pos : tk_t.start])
                    cur_pos = toks_f[idx_t + 1].end + 1
                    idx_t += 2
                    continue
                idx_t += 1
            if cur_pos < len(frag):
                pieces.append(frag[cur_pos:])
            return "".join(pieces)

        inner_expanded: List[Tuple[str, str]] = []
        inner_base_low = inner_base.lower()
        inner_alias_low = inner_alias.lower()
        for it in inner_spec.select_items:
            raw_in = it.raw_expr.strip()
            star_in = _star_qualifier(raw_in, self.dialect)
            is_inner_star = star_in == "" or star_in in (inner_base_low, inner_alias_low)
            if is_inner_star:
                ts = self._schemas_lower[inner_base_low]
                for c_def in ts.star_columns():
                    inner_expanded.append((c_def.name, quote_sql_identifier(c_def.name, self.dialect, allow_qualified=False)))
            elif star_in is not None:
                return v
            else:
                cleaned_e = _strip_inner_alias(raw_in).strip()
                wrapped_e = cleaned_e if _is_single_identifier_lexeme(cleaned_e) else f"({cleaned_e})"
                inner_expanded.append((it.alias, wrapped_e))

        if alias_col_names:
            if len(alias_col_names) > len(inner_expanded):
                return v
            inner_expanded = [
                (alias_col_names[idx] if idx < len(alias_col_names) else cname, expr)
                for idx, (cname, expr) in enumerate(inner_expanded)
            ]

        col_map: Dict[str, str] = {cname.lower(): expr for cname, expr in inner_expanded}

        # If HAVING references an outer SELECT alias that collides with an inner
        # column name (e.g. `SUM(v) AS v ... HAVING v >= 10`), bail out rather than
        # substituting the inner expression into HAVING.
        if v.having_clause:
            outer_agg_aliases = {
                it.alias.lower()
                for it in v.select_items
                if it.alias and (it.is_aggregate or it.alias.lower() != it.raw_expr.strip().lower())
            }
            if outer_agg_aliases & set(col_map.keys()):
                return v

        outer_alias = v.joins[0].alias

        def _subst(frag: Optional[str]) -> Optional[str]:
            if frag is None:
                return None
            toks = _tokenize_sql(frag, read=sg_d)
            if not toks:
                return frag
            out: List[str] = []
            cursor = 0
            i = 0
            n = len(toks)
            while i < n:
                tk = toks[i]
                if (
                    tk.token_type in (SQLGlotTokenType.VAR, SQLGlotTokenType.IDENTIFIER)
                    and i + 2 < n
                    and toks[i + 1].token_type == SQLGlotTokenType.DOT
                    and _is_word_or_ident_token(toks[i + 2])
                ):
                    tbl_u = tk.text.lower()
                    col_u = toks[i + 2].text.lower()
                    if tbl_u in {outer_alias.lower(), (cte_or_sub_alias or "").lower()}:
                        if tk.start > cursor:
                            out.append(frag[cursor:tk.start])
                        rep = col_map[col_u] if col_u in col_map else toks[i + 2].text
                        out.append(rep)
                        cursor = toks[i + 2].end + 1
                        i += 3
                        continue
                if tk.token_type in (SQLGlotTokenType.VAR, SQLGlotTokenType.IDENTIFIER):
                    is_after_dot = (i > 0 and toks[i - 1].token_type == SQLGlotTokenType.DOT)
                    is_before_dot = (i + 1 < n and toks[i + 1].token_type == SQLGlotTokenType.DOT)
                    is_fn = (
                        tk.token_type != SQLGlotTokenType.IDENTIFIER
                        and i + 1 < n
                        and toks[i + 1].token_type == SQLGlotTokenType.L_PAREN
                    )
                    if not is_after_dot and not is_before_dot and not is_fn:
                        col_u = tk.text.lower()
                        if col_u in col_map:
                            if tk.start > cursor:
                                out.append(frag[cursor:tk.start])
                            out.append(col_map[col_u])
                            cursor = tk.end + 1
                            i += 1
                            continue
                i += 1
            if cursor < len(frag):
                out.append(frag[cursor:])
            return "".join(out)

        outer_alias_set = {outer_alias.lower(), (cte_or_sub_alias or "").lower()}
        new_items: List[SelectItem] = []
        for it in v.select_items:
            raw_out = it.raw_expr.strip()
            star_out = _star_qualifier(raw_out, self.dialect)
            is_outer_star = star_out == "" or (star_out is not None and star_out in outer_alias_set)
            if is_outer_star:
                for cname, cexpr in inner_expanded:
                    q_al = quote_sql_identifier(cname, self.dialect, allow_qualified=False)
                    new_items.append(_parse_select_item(f"{cexpr} AS {q_al}", 0, dialect=self.dialect))
            elif star_out is not None:
                return v
            else:
                sub_raw = _subst(it.raw_expr) or it.raw_expr
                q_al = quote_sql_identifier(it.alias, self.dialect, allow_qualified=False)
                parsed = _parse_select_item(f"{sub_raw} AS {q_al}", 0, dialect=self.dialect)
                new_items.append(parsed)

        inner_w = None
        if inner_spec.where_clause:
            inner_w = _strip_inner_alias(inner_spec.where_clause).strip()
        outer_w = _subst(v.where_clause)
        if inner_w and outer_w:
            comb_w = f"({inner_w}) AND ({outer_w})"
        else:
            comb_w = inner_w or outer_w

        new_grps = tuple(_subst(g) or g for g in v.group_by_cols)
        new_hav = _subst(v.having_clause)

        sel_str = ", ".join(
            f"{it.raw_expr} AS {quote_sql_identifier(it.alias, self.dialect, allow_qualified=False)}"
            for it in new_items
        )
        Dist = "DISTINCT " if v.has_top_level_distinct else ""
        q_inner_base = quote_sql_identifier(inner_base, self.dialect, allow_qualified=False)
        if self.ir.bound_sources:
            q_inner_base = self._q_source(inner_base)  # keeps the schema it was bound to
        rebuilt_sql = f"SELECT {Dist}{sel_str} FROM {q_inner_base}"
        if comb_w:
            rebuilt_sql += f" WHERE {comb_w}"
        if new_grps:
            rebuilt_sql += f" GROUP BY {', '.join(new_grps)}"
        if new_hav:
            rebuilt_sql += f" HAVING {new_hav}"

        return ViewSpec(
            view_name=v.view_name,
            raw_select_sql=rebuilt_sql,
            base_table=inner_base,
            joins=(JoinSpec(join_type="FROM", table_name=inner_base, alias=inner_base),),
            referenced_tables=(inner_base,),
            select_items=tuple(new_items),
            where_clause=comb_w,
            group_by_cols=new_grps,
            having_clause=new_hav,
            has_cte=False,
            has_window_func=False,
            has_compound_set_op=False,
            has_top_level_distinct=v.has_top_level_distinct,
            has_limit_or_order=False,
            has_subquery_in_from=False,
            user_indexes=v.user_indexes,
            original_select_sql=v.original_select_sql,
            referenced_plain_views=v.referenced_plain_views,
            native_aggregates=v.native_aggregates,
            native_scalar_types=v.native_scalar_types,
            native_result_types=v.native_result_types,
            sqlite_result_columns=v.sqlite_result_columns,
            unclassified_functions=v.unclassified_functions,
            functions_classified=v.functions_classified,
            sqlite_builtin_functions=v.sqlite_builtin_functions,
            engine_tables=v.engine_tables,
            engine_read_columns=v.engine_read_columns,
            engine_functions=v.engine_functions,
            dependency_mismatch=v.dependency_mismatch,
            code_search_path=v.code_search_path,
            session_pins=v.session_pins,
            strict_dml=v.strict_dml,
        )

    def _decompose_compound_aggregates_and_having(
        self,
    ) -> Tuple[List[SelectItem], Dict[str, str], Optional[str], bool]:
        """
        Decomposes compound aggregate expressions in SELECT (e.g. `COALESCE(SUM(a), 0) - COALESCE(SUM(b), 0) AS net`)
        and aggregate calls in `HAVING` into elementary `SelectItem`s stored in the backing table,
        plus reader-view projection expressions and a backing-table `WHERE` filter for `HAVING`.
        """
        v = self.view
        work_items: List[SelectItem] = []
        reader_exprs: Dict[str, str] = {}
        elem_counter = 0

        # Map canonical aggregate call string -> backing column alias
        sg_d = _sqlglot_dialect(self.dialect)
        agg_call_to_alias: Dict[str, str] = {}
        for it in v.select_items:
            if it.is_aggregate and it.agg_func is not None:
                unwrapped_it = _unwrap_outer_parens(it.raw_expr.strip(), dialect=self.dialect)
                it_toks = _tokenize_sql(unwrapped_it, read=sg_d)
                if len(it_toks) >= 4 and _is_pg_catalog_qualified(it_toks, 2, self.dialect):
                    it_toks = it_toks[2:]
                agg_call_to_alias[" ".join(t.text.upper() for t in it_toks)] = it.alias

        def _extract_agg_calls_from_expr(expr_str: str) -> Tuple[str, bool]:
            nonlocal elem_counter
            toks = _tokenize_sql(expr_str, read=sg_d)
            if not toks:
                return expr_str, True
            out_parts: List[str] = []
            idx = 0
            n = len(toks)
            cursor = 0
            agg_targets = {
                "COUNT", "SUM", "TOTAL", "AVG", "MIN", "MAX",
                "VAR_POP", "VARIANCE", "VAR_SAMP", "STDDEV_POP", "STDDEV", "STD", "STDDEV_SAMP",
                "BIT_AND", "BIT_OR", "BIT_XOR", "BOOL_AND", "EVERY", "BOOL_OR",
            }
            while idx < n:
                tk = toks[idx]
                has_dot_prefix = idx >= 1 and toks[idx - 1].token_type == SQLGlotTokenType.DOT
                is_pg_cat = _is_pg_catalog_qualified(toks, idx, self.dialect)
                if has_dot_prefix and not is_pg_cat:
                    idx += 1
                    continue
                fn_up = _unquote_ident(tk.text, dialect=self.dialect).upper() if is_pg_cat else tk.text.upper()
                if fn_up in agg_targets and idx + 1 < n and toks[idx + 1].token_type == SQLGlotTokenType.L_PAREN:
                    depth = 0
                    rp_idx = -1
                    has_top_level_comma = False
                    for j in range(idx + 1, n):
                        if toks[j].token_type == SQLGlotTokenType.L_PAREN:
                            depth += 1
                        elif toks[j].token_type == SQLGlotTokenType.R_PAREN:
                            depth -= 1
                            if depth == 0:
                                rp_idx = j
                                break
                        elif toks[j].token_type == SQLGlotTokenType.COMMA and depth == 1:
                            has_top_level_comma = True
                    if self.dialect == Dialect.SQLITE and fn_up in ("MIN", "MAX") and has_top_level_comma:
                        # SQLite multi-argument min/max is scalar; recurse into its arguments.
                        idx += 1
                        continue
                    if rp_idx != -1:
                        end_tok_idx = rp_idx
                        if (
                            rp_idx + 4 < n
                            and toks[rp_idx + 1].token_type == SQLGlotTokenType.FILTER
                            and toks[rp_idx + 2].token_type == SQLGlotTokenType.L_PAREN
                            and toks[rp_idx + 3].token_type == SQLGlotTokenType.WHERE
                        ):
                            f_depth = 0
                            f_rp = -1
                            for k in range(rp_idx + 2, n):
                                if toks[k].token_type == SQLGlotTokenType.L_PAREN:
                                    f_depth += 1
                                elif toks[k].token_type == SQLGlotTokenType.R_PAREN:
                                    f_depth -= 1
                                    if f_depth == 0:
                                        f_rp = k
                                        break
                            if f_rp != -1:
                                end_tok_idx = f_rp
                        call_start = toks[idx - 2].start if is_pg_cat else tk.start
                        full_call = expr_str[call_start : toks[end_tok_idx].end + 1]
                        unqual_call = expr_str[tk.start : toks[end_tok_idx].end + 1]
                        norm_key = " ".join(t.text.upper() for t in _tokenize_sql(unqual_call, read=sg_d))
                        if norm_key in agg_call_to_alias:
                            col_al = agg_call_to_alias[norm_key]
                        else:
                            elem_counter += 1
                            col_al = f"__mv_elem_{elem_counter}"
                            parsed_el = _parse_single_agg_expr(full_call, col_al, dialect=self.dialect)
                            if parsed_el is None:
                                return expr_str, False
                            agg_call_to_alias[norm_key] = col_al
                            work_items.append(parsed_el)
                        if call_start > cursor:
                            out_parts.append(expr_str[cursor:call_start])
                        out_parts.append(self._q(col_al))
                        cursor = toks[end_tok_idx].end + 1
                        idx = end_tok_idx + 1
                        continue
                idx += 1
            if cursor < len(expr_str):
                out_parts.append(expr_str[cursor:])
            rewritten = "".join(out_parts)
            if _contains_aggregate_call(
                rewritten, dialect=self.dialect, extra_names=frozenset(n for n, _ in self.view.native_aggregates)
            ):
                # An aggregate without an algebraic rule (JSON_AGG, mode(),
                # percentile_cont, ...) is left in place: the expression is not
                # decomposable and the view is maintained by recomputing it.
                return expr_str, False
            return rewritten, True

        # An aggregate inside a scalar subquery belongs to that subquery, not
        # to the view's groups; the decomposition below would replace it with
        # the outer group's stored value (wrong values, or "Subquery returns
        # more than 1 row"). A HAVING clause holding one is not decomposed
        # (all_ok=False): the strategy selection falls back to a mode that
        # evaluates the original clause (announced as a fallback diagnostic).
        # A projected column holding one is refused (its type is not derived).
        subquery_agg_texts = {
            text
            for text in [it.raw_expr for it in v.select_items if it.is_aggregate] + (
                [v.having_clause] if v.having_clause else []
            )
            if _has_subquery_aggregate(text, self.dialect)
        }

        all_ok = True
        for it in v.select_items:
            if (it.is_aggregate and it.raw_expr in subquery_agg_texts) or (
                not it.is_aggregate and _mixes_outer_and_subquery_aggregates(it.raw_expr, self.dialect)
            ):
                # A projected column holding a subquery aggregate would be
                # stored: its result type is not derived (a fallback would
                # store e.g. SUM(x) + (SELECT MAX(v) ..) as DOUBLE where the
                # engine returns BIGINT/DECIMAL), so it stays refused.
                raise UnsupportedMaterializedViewError(
                    f"View '{self.logical_view_name}' uses an aggregate inside a scalar subquery in an "
                    f"aggregated projection ({it.raw_expr.strip()[:120]}), which is not maintained."
                )
            if not it.is_aggregate or it.agg_func is not None:
                work_items.append(it)
                if (
                    self.subdialect == EngineSubdialect.MARIADB
                    and it.agg_func in (
                        AggFunc.VAR_POP,
                        AggFunc.VAR_SAMP,
                        AggFunc.STDDEV_POP,
                        AggFunc.STDDEV_SAMP,
                    )
                ):
                    result_scale = self._mariadb_statistical_result_scale(it)
                    if 0 <= result_scale < self.MARIADB_NOT_FIXED_DEC:
                        reader_exprs[it.alias] = f"{self._mariadb_statistic_reader_expr(it.alias, result_scale)} AS {self._q(it.alias)}"
                    else:
                        reader_exprs[it.alias] = it.alias
                elif self.dialect == Dialect.MYSQL and it.agg_func in (AggFunc.BIT_OR, AggFunc.BIT_XOR):
                    # Keep COALESCE's result type unsigned, matching MySQL's
                    # BIT_* aggregate contract (unsigned 64-bit integer).
                    q_al = self._q(it.alias)
                    reader_exprs[it.alias] = f"COALESCE({q_al}, CAST(0 AS UNSIGNED)) AS {q_al}"
                elif self.dialect == Dialect.MYSQL and it.agg_func == AggFunc.BIT_AND:
                    q_al = self._q(it.alias)
                    reader_exprs[it.alias] = f"COALESCE({q_al}, CAST(18446744073709551615 AS UNSIGNED)) AS {q_al}"
                else:
                    reader_exprs[it.alias] = it.alias
            else:
                rewritten_e, ok = _extract_agg_calls_from_expr(it.raw_expr)
                if not ok:
                    all_ok = False
                    work_items.append(it)
                    reader_exprs[it.alias] = it.alias
                else:
                    reader_exprs[it.alias] = f"{self._read_as_bound_type(it.alias, f'({rewritten_e})')} AS {self._q(it.alias)}"

        rewritten_having: Optional[str] = None
        if v.having_clause:
            # The group keys are read before the aggregates become store columns: a store column of an aggregate
            # may carry the name of a group key's source column.
            rh, ok_h = (
                (v.having_clause, False)
                if v.having_clause in subquery_agg_texts
                else _extract_agg_calls_from_expr(self._having_over_stored_group_keys(v.having_clause))
            )
            if ok_h:
                # Also strip table qualifiers on group columns in HAVING if they match group aliases
                qual_group_map: Dict[Tuple[str, str], str] = {}
                for g_it in v.select_items:
                    if g_it.is_aggregate:
                        continue
                    try:
                        g_node = parse_sql_ast(g_it.raw_expr, dialect=self.dialect)
                    except sqlglot.errors.SqlglotError:
                        continue
                    if isinstance(g_node, sqlglot_exp.Column) and g_node.name and g_node.table and not g_node.args.get("db"):
                        qual_group_map[(g_node.table.lower(), g_node.name.lower())] = self._q(g_it.alias)
                if qual_group_map:
                    try:
                        rh_toks = _tokenize_sql(rh, read=sg_d)
                    except sqlglot.errors.SqlglotError:
                        rh_toks = []
                    if rh_toks:
                        rh_parts: List[str] = []
                        rh_cur = 0
                        rh_i = 0
                        while rh_i < len(rh_toks):
                            if (
                                rh_i + 2 < len(rh_toks)
                                and _is_word_or_ident_token(rh_toks[rh_i])
                                and rh_toks[rh_i + 1].token_type == SQLGlotTokenType.DOT
                                and _is_word_or_ident_token(rh_toks[rh_i + 2])
                            ):
                                pair_k = (rh_toks[rh_i].text.lower(), rh_toks[rh_i + 2].text.lower())
                                repl_al = qual_group_map.get(pair_k)
                                if repl_al is not None:
                                    if rh_toks[rh_i].start > rh_cur:
                                        rh_parts.append(rh[rh_cur : rh_toks[rh_i].start])
                                    rh_parts.append(repl_al)
                                    rh_cur = rh_toks[rh_i + 2].end + 1
                                    rh_i += 3
                                    continue
                            rh_i += 1
                        if rh_cur < len(rh):
                            rh_parts.append(rh[rh_cur:])
                        rh = "".join(rh_parts)
                rewritten_having = rh
            else:
                all_ok = False
                rewritten_having = v.having_clause

        return work_items, reader_exprs, rewritten_having, all_ok

    def _having_group_key_lookup(self) -> Callable[[sqlglot_exp.Expr], Optional[Tuple[str, str]]]:
        """``lookup(node)``: ``(group expression, store column)`` when ``node`` is a group key of the view that a
        HAVING reads outside aggregates, windows and subqueries (matched on the key's spelling, whatever the
        letter case of its identifiers and, for a single source, its table qualifier), else None."""
        sg_d = _sqlglot_dialect(self.dialect)
        single_source = len(self.view.joins) <= 1

        def key_of(node: sqlglot_exp.Expr) -> str:
            node = node.copy()
            fold_written_types(node)
            for col in [node, *node.find_all(sqlglot_exp.Column)]:
                if isinstance(col, sqlglot_exp.Column):
                    if single_source:
                        col.set("table", None)
                    col.set("this", sqlglot_exp.Identifier(this=col.name.lower(), quoted=False))
            return node.sql(sg_d)

        keys: Dict[str, Tuple[str, str]] = {}
        for group_expr in self._resolve_effective_group_by_exprs():
            try:
                keys[key_of(parse_sql_ast(group_expr, dialect=self.dialect))] = (group_expr, self._group_col_alias(group_expr))
            except sqlglot.errors.SqlglotError:
                continue

        def lookup(node: sqlglot_exp.Expr) -> Optional[Tuple[str, str]]:
            if isinstance(node, (sqlglot_exp.Literal, sqlglot_exp.Boolean, sqlglot_exp.Null, sqlglot_exp.Identifier)):
                return None
            if node.find_ancestor(sqlglot_exp.AggFunc, sqlglot_exp.Window, sqlglot_exp.Query) is not None:
                return None
            return keys.get(key_of(node))

        return lookup

    def _having_over_stored_group_keys(self, having: str) -> str:
        """``having`` with each reference to a group key (outside aggregates and subqueries) replaced by the store
        column that holds the key: the reader filters the store, whose key column carries the select alias or,
        when the key is not selected, the hidden ``__mv_grp_*`` name, never the source column's."""
        lookup = self._having_group_key_lookup()
        try:
            root = parse_sql_ast(having, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return having
        changed = False

        def to_stored(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            nonlocal changed
            found = lookup(node)
            if found is None or (isinstance(node, sqlglot_exp.Column) and not node.table and node.name == found[1]):
                return node
            changed = True
            return parse_sql_ast(self._q(found[1]), dialect=self.dialect)

        rewritten = root.transform(to_stored)
        return rewritten.sql(_sqlglot_dialect(self.dialect)) if changed else having

    def _having_with_select_aliases_resolved(self, root: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
        """``root`` (a HAVING) with each unqualified name that is a SELECT alias replaced by the aliased expression.

        MySQL and MariaDB resolve a name in HAVING to a select alias before a base column (measured on MySQL 8.4 and
        MariaDB 11.8: ``SELECT o AS cs ... HAVING cs = 10`` reads ``o``), so a reference means the expression its
        alias stands for, however it is spelled. An alias of an aggregate is left alone, and so is any name inside an
        aggregate, a window or a subquery, where it reads base columns."""
        aliased = {it.alias.lower(): it for it in self.view.select_items}
        if len(aliased) != len(self.view.select_items):
            return root  # an alias named twice is ambiguous: the server refuses it, nothing is resolved here

        def resolve(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            if not isinstance(node, sqlglot_exp.Column) or node.table:
                return node
            item = aliased.get(node.name.lower())
            if item is None or item.is_aggregate:
                return node
            if node.find_ancestor(sqlglot_exp.AggFunc, sqlglot_exp.Window, sqlglot_exp.Query) is not None:
                return node
            return parse_sql_ast(item.raw_expr, dialect=self.dialect)

        return root.transform(resolve)

    def _refuse_having_on_spelling_variant_key(self) -> None:
        """MariaDB: refuse a HAVING that reads a group key whose rows can differ in spelling.

        MariaDB moves the part of a top-level SELECT's HAVING that holds no aggregate in front of the grouping and
        evaluates it on each row; the same query as an INSERT..SELECT, a derived table or a CREATE TABLE ... AS
        evaluates it on the group's first row (measured on MariaDB 11.8: ``GROUP BY cs HAVING BINARY cs = 'a '``
        over 'a', 'A', 'a ' under utf8mb4_unicode_ci returns one group of one row for the SELECT and none for the
        others). That is the same thing while every row of a group has the key's value; it is not under a
        collation that merges spellings. A view read as a SELECT cannot then be refreshed from its own query nor
        recomputed per group, and the store holds one spelling per group: no strategy is exact, so it is refused.
        MySQL evaluates the HAVING on the group in every context and keeps the view supported."""
        if self.subdialect != EngineSubdialect.MARIADB or not self.view.having_clause:
            return
        lookup = self._having_group_key_lookup()
        try:
            root = self._having_with_select_aliases_resolved(parse_sql_ast(self.view.having_clause, dialect=self.dialect))
        except sqlglot.errors.SqlglotError:
            return
        for node in root.walk():
            found = lookup(node)
            if found is None:
                continue
            if _is_collation_invariant_key_use(node):
                continue
            try:
                spelling_variant = self._key_spelling_sensitive(self._key_class_for_key(found[0]))
            except UnsupportedMaterializedViewError:
                spelling_variant = True  # a key whose collation cannot be derived is not known to be spelled alike
            if spelling_variant:
                raise UnsupportedMaterializedViewError(
                    f"View '{self.logical_view_name}' reads the group key {found[0].strip()} in HAVING, and rows of "
                    "one group can differ in its spelling (case, trailing spaces) under its collation: MariaDB "
                    "evaluates a HAVING without aggregates on each row of a SELECT, but on the first row of a "
                    "group when the same query fills a table, so no maintenance strategy can reproduce the "
                    "SELECT. Filter on the key when reading the view instead of in HAVING, or give the key a "
                    "binary NO PAD collation (utf8mb4_nopad_bin), under which every row of a group is spelled alike."
                )

    def _resolve_effective_group_by_exprs(self) -> Tuple[str, ...]:
        if not self.view.group_by_cols:
            return ()
        resolved: List[str] = []
        alias_to_raw = {
            it.alias.lower(): it.raw_expr.strip()
            for it in self.view.select_items
            if not it.is_aggregate
        }
        non_base_alias_to_raw = {
            al: raw_e
            for al, raw_e in alias_to_raw.items()
            # GROUP BY reads a source column before an alias, SQLite's implicit rowid included.
            if self._lookup_col_def(al) is None and not self._is_implicit_sqlite_rowid(al) and raw_e.lower() != al
        }
        sg_dialect = _sqlglot_dialect(self.dialect)
        for g in self.view.group_by_cols:
            gs = g.strip()
            position = _group_by_position(gs, self.dialect, self.subdialect)
            if position is not None:
                pos = position - 1
                if 0 <= pos < len(self.view.select_items):
                    resolved.append(self.view.select_items[pos].raw_expr.strip())
                    continue
            gs_unq_low = _strip_outer_ident_quotes(gs).lower()
            if gs_unq_low in non_base_alias_to_raw:
                resolved.append(non_base_alias_to_raw[gs_unq_low])
                continue
            try:
                ge_ast: Any = parse_sql_ast(gs, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                resolved.append(gs)
                continue
            if (
                isinstance(ge_ast, sqlglot_exp.Collate)
                and isinstance(ge_ast.this, sqlglot_exp.Literal)
                and not ge_ast.this.args.get("is_string")
                and str(ge_ast.this.this).isdigit()
                and ge_ast.expression is not None
            ):
                pos = int(str(ge_ast.this.this)) - 1
                if 0 <= pos < len(self.view.select_items):
                    raw_pos = self.view.select_items[pos].raw_expr.strip()
                    resolved.append(f"({raw_pos}) COLLATE {ge_ast.expression.sql(sg_dialect)}")
                    continue
            if non_base_alias_to_raw:
                changed = False

                def _subst(cur: Any) -> Any:
                    nonlocal changed
                    if isinstance(cur, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
                        return cur
                    if (
                        isinstance(cur, sqlglot_exp.Column)
                        and not cur.table
                        and cur.name.lower() in non_base_alias_to_raw
                    ):
                        try:
                            rep_ast = parse_sql_ast(
                                non_base_alias_to_raw[cur.name.lower()],
                                dialect=self.dialect,
                            )
                            changed = True
                            return sqlglot_exp.Paren(this=rep_ast)
                        except sqlglot.errors.SqlglotError:
                            return cur
                    if not hasattr(cur, "args"):
                        return cur
                    for arg_k, arg_v in list(cur.args.items()):
                        if hasattr(arg_v, "args"):
                            nv = _subst(arg_v)
                            if nv is not arg_v:
                                cur.set(arg_k, nv)
                        elif isinstance(arg_v, list):
                            cur.set(
                                arg_k,
                                [_subst(x) if hasattr(x, "args") else x for x in arg_v],
                            )
                    return cur

                rewritten_ast = _subst(ge_ast.copy())
                if changed:
                    resolved.append(rewritten_ast.sql(sg_dialect))
                    continue
            resolved.append(gs)
        return tuple(resolved)

    def _can_use_single_table_algebraic(self) -> bool:
        v = self.view
        has_any_agg = any(it.is_aggregate for it in v.select_items)
        if (
            not has_any_agg
            or not self._decomposed_ok
            or v.has_cte
            or v.has_window_func
            or v.has_compound_set_op
            or v.has_top_level_distinct
            or v.has_limit_or_order
            or v.has_subquery_in_from
            or len(v.joins) != 1
            or len(v.referenced_tables) != 1
        ):
            return False
        if v.where_clause and _has_subquery_ast(v.where_clause, dialect=self.dialect):
            return False
        if not self._non_aggregate_items_follow_group_columns():
            return False

        allowed_aggs = {
            AggFunc.COUNT_STAR,
            AggFunc.COUNT_COL,
            AggFunc.SUM,
            AggFunc.TOTAL,
            AggFunc.AVG,
            AggFunc.MIN,
            AggFunc.MAX,
            AggFunc.VAR_POP,
            AggFunc.VAR_SAMP,
            AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP,
            AggFunc.BIT_AND,
            AggFunc.BIT_OR,
            AggFunc.BIT_XOR,
            AggFunc.BOOL_AND,
            AggFunc.BOOL_OR,
        }
        for it in self._working_select_items:
            if _has_subquery_ast(it.raw_expr, dialect=self.dialect):
                return False
            if it.is_aggregate:
                if it.agg_func not in allowed_aggs:
                    return False
                if it.is_distinct:
                    if it.agg_func not in (AggFunc.COUNT_COL, AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG):
                        return False
                    if it.filter_where:
                        return False
        return True

    def _having_subquery_could_capture_group_column(self) -> bool:
        """Whether a subquery of the HAVING reads an outer column by a name one
        of its own relations also has. The reader view evaluates HAVING over the
        backing table, where the group column ``x.w`` is spelled ``w``: inside
        the subquery that would bind to the inner ``w``. A relation whose columns
        are not known counts as having it."""
        if not self.view.having_clause:
            return False
        root = parse_sql_ast(self.view.having_clause, dialect=self.dialect)
        for block in root.find_all(sqlglot_exp.Select):
            if block.find_ancestor(sqlglot_exp.Select) is not None:
                continue  # inside the outermost subquery, which is looked at whole
            inner = {t.alias_or_name.lower() for t in block.find_all(sqlglot_exp.Table, sqlglot_exp.Subquery)}
            outer = {c.name.lower() for c in block.find_all(sqlglot_exp.Column) if c.table and c.table.lower() not in inner}
            if not outer:
                continue
            for table in block.find_all(sqlglot_exp.Table):
                schema = self._schemas_lower.get(table.name.lower())
                if schema is None or outer & {name.lower() for name in schema.columns}:
                    return True
        return False

    def _non_aggregate_items_follow_group_columns(self) -> bool:
        """Whether every column a select item reads outside its aggregate calls
        is a GROUP BY column, or sits inside a subexpression that is itself a
        GROUP BY expression.

        The algebraic delta keeps such an item next to the group key and merges
        delta rows per key, which is exact only when the item is a function of
        the key (``upper(s)`` grouped by ``s``). An item over other columns is
        legal when the key determines them (PostgreSQL and MySQL accept
        ``concat(s, v)`` grouped by the primary key): its value changes with the
        row while the key stays, so the delta rows of one key disagree
        (``ON CONFLICT DO UPDATE command cannot affect row a second time``) and
        the stored value would go stale. A column read only inside a
        non-injective group expression (``s`` under ``GROUP BY id, lower(s)``)
        is not determined by the key either. Such views are recomputed per
        group. Columns are compared by name, and by qualifier too when both
        sides have one (an unqualified column of a valid view is unambiguous)."""
        native_aggregate_names = frozenset(n for n, _ in self.view.native_aggregates)
        group_asts = []
        group_cols: Set[Tuple[str, str]] = set()
        for g in self._effective_group_by_exprs:
            try:
                node = parse_sql_ast(g, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return False
            # A collated or parenthesised expression is the same expression: the
            # key's equal spellings (COLLATE NOCASE, NUMERIC scale) are handled
            # where the delta is merged, not by the item's dependence on the key.
            node = _unwrap_group_expr(node)
            group_asts.append(node)
            if isinstance(node, sqlglot_exp.Column):
                group_cols.update(_column_refs(node))
        for it in (*self.view.select_items, *self._working_select_items):
            try:
                item = parse_sql_ast(it.raw_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return False
            for col in item.find_all(sqlglot_exp.Column):
                if not isinstance(col.this, sqlglot_exp.Identifier):
                    continue  # a schema-qualified call sqlglot wraps as a column, or a star
                chain: List[sqlglot_exp.Expr] = []
                node: Optional[sqlglot_exp.Expr] = col
                while node is not None:
                    chain.append(node)
                    node = node.parent
                if any(
                    isinstance(n, sqlglot_exp.Filter)
                    or _is_aggregate_call_node(n, self.dialect, native_aggregate_names)
                    for n in chain
                ):
                    continue  # inside an aggregate call
                if any(_same_expr_modulo_qualifiers(n, g) for n in chain for g in group_asts):
                    continue  # inside a GROUP BY expression
                if not any(
                    n == col.name.lower() and (not col.table or not q or q == col.table.lower()) for q, n in group_cols
                ):
                    return False
        return True

    def _can_use_join_algebraic(self) -> bool:
        v = self.view
        has_any_agg = any(it.is_aggregate for it in v.select_items)
        if (
            not has_any_agg
            or not self._decomposed_ok
            or v.has_cte
            or v.has_window_func
            or v.has_compound_set_op
            or v.has_top_level_distinct
            or v.has_limit_or_order
            or v.has_subquery_in_from
            or len(v.joins) < 2
        ):
            return False
        # The reader view evaluates HAVING, subqueries included, against the
        # backing table; the WHERE and ON conditions are evaluated on write.
        filters = (v.where_clause, *(j.on_condition for j in v.joins))
        if any(f and _has_subquery_ast(f, dialect=self.dialect) for f in filters):
            return False  # writes to the subquery's tables would go unseen
        if self._having_subquery_could_capture_group_column():
            return False
        if not self._non_aggregate_items_follow_group_columns():
            return False

        # Only INNER JOIN and CROSS JOIN are algebraically linear
        seen_tables: Set[str] = set()
        for j in v.joins:
            if j.join_type not in ("FROM", "INNER JOIN", "CROSS JOIN"):
                return False
            t_low = j.table_name.lower()
            if t_low not in self._schemas_lower or t_low in seen_tables:
                return False
            seen_tables.add(t_low)

        allowed_aggs = {
            AggFunc.COUNT_STAR,
            AggFunc.COUNT_COL,
            AggFunc.SUM,
            AggFunc.TOTAL,
            AggFunc.AVG,
            AggFunc.MIN,
            AggFunc.MAX,
            AggFunc.VAR_POP,
            AggFunc.VAR_SAMP,
            AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP,
            AggFunc.BIT_XOR,
            AggFunc.BOOL_AND,
            AggFunc.BOOL_OR,
        }
        for it in self._working_select_items:
            if _has_subquery_ast(it.raw_expr, dialect=self.dialect):
                return False
            if it.is_aggregate:
                if it.is_distinct or it.agg_func not in allowed_aggs:
                    return False
        return True

    def _can_use_zset_setop(self) -> bool:
        v = self.view
        if (
            not v.has_compound_set_op
            or v.has_cte
            or v.has_window_func
            or v.has_limit_or_order
        ):
            return False
        branches = self._parse_setop_branches()
        return branches is not None and len(branches) >= 2

    def _can_use_zset_distinct(self) -> bool:
        v = self.view
        if (
            not v.has_top_level_distinct
            or any(it.is_aggregate for it in v.select_items)
            or v.group_by_cols
            or v.having_clause
            or v.has_cte
            or v.has_window_func
            or v.has_compound_set_op
            or v.has_limit_or_order
            or v.has_subquery_in_from
            or len(v.joins) != 1
            or len(v.referenced_tables) != 1
        ):
            return False
        if v.where_clause and _has_subquery_ast(v.where_clause, dialect=self.dialect):
            return False
        if any(it.raw_expr.strip() == "*" or _has_subquery_ast(it.raw_expr, dialect=self.dialect) for it in v.select_items):
            return False
        return True

    def _can_use_zset_projection(self) -> bool:
        v = self.view
        if (
            any(it.is_aggregate for it in v.select_items)
            or v.group_by_cols
            or v.having_clause
            or v.has_top_level_distinct
            or v.has_cte
            or v.has_window_func
            or v.has_compound_set_op
            or v.has_limit_or_order
            or v.has_subquery_in_from
            or len(v.joins) != 1
            or len(v.referenced_tables) != 1
            or self.primary_schema is None
        ):
            return False
        if v.where_clause and _has_subquery_ast(v.where_clause, dialect=self.dialect):
            return False
        if len(v.select_items) == 1 and v.select_items[0].raw_expr.strip() == "*":
            return False
        if not any(c.primary_key for c in self.primary_schema.columns.values()):
            return False
        for it in v.select_items:
            if _has_subquery_ast(it.raw_expr, dialect=self.dialect):
                return False
        return True

    def _extract_union_all_agg_metadata(
        self,
    ) -> Optional[Tuple[str, str, Tuple[ViewSpec, ...]]]:
        v = self.view
        has_any_agg = any(it.is_aggregate for it in v.select_items)
        if (
            not has_any_agg
            or not self._decomposed_ok
            or v.has_compound_set_op
            or v.has_window_func
            or v.has_limit_or_order
            or v.has_top_level_distinct
        ):
            return None
        if v.where_clause and _has_subquery_ast(v.where_clause, dialect=self.dialect):
            return None

        allowed_aggs = {
            AggFunc.COUNT_STAR,
            AggFunc.COUNT_COL,
            AggFunc.SUM,
            AggFunc.TOTAL,
            AggFunc.AVG,
            AggFunc.MIN,
            AggFunc.MAX,
            AggFunc.VAR_POP,
            AggFunc.VAR_SAMP,
            AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP,
            AggFunc.BIT_XOR,
            AggFunc.BOOL_AND,
            AggFunc.BOOL_OR,
        }
        for it in self._working_select_items:
            if _has_subquery_ast(it.raw_expr, dialect=self.dialect):
                return None
            if it.is_aggregate and (it.is_distinct or it.agg_func not in allowed_aggs):
                return None

        inner_union_sql: Optional[str] = None
        sub_alias: str = "__mv_u"
        try:
            q_ast = parse_sql_ast(v.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        if not isinstance(q_ast, sqlglot_exp.Select):
            return None

        sg_d = _sqlglot_dialect(self.dialect)

        def _has_column_alias_list(node: Any) -> bool:
            # `AS u(k, y, x)` / `WITH u(k, y, x)` renames the UNION columns
            # positionally; the compiled maintenance names them by the first
            # branch's aliases, so such a view is not decomposed here.
            alias_node = node.args.get("alias") if isinstance(node, sqlglot_exp.Expr) else None
            return isinstance(alias_node, sqlglot_exp.TableAlias) and bool(alias_node.columns)

        # The UNION ALL source must be the only FROM item: the compiled
        # maintenance and initial population aggregate the UNION alone, so a
        # JOIN (or comma join) beside it would be silently dropped.
        if q_ast.args.get("joins"):
            return None
        from_clause = q_ast.args.get("from_") or q_ast.args.get("from")
        if not isinstance(from_clause, sqlglot_exp.From) or _has_column_alias_list(from_clause.this):
            return None
        if v.has_cte:
            with_node = q_ast.args.get("with_") or q_ast.args.get("with")
            if not isinstance(with_node, sqlglot_exp.With) or bool(with_node.args.get("recursive")) or len(with_node.expressions) != 1:
                return None
            cte_node = with_node.expressions[0]
            if _has_column_alias_list(cte_node):
                return None
            cte_name = cte_node.alias
            if len(v.joins) != 1 or v.joins[0].table_name.lower() != cte_name.lower():
                return None
            inner_union_ast = cte_node.this
            inner_union_sql = _extract_verbatim_cte_or_subquery_sql(v.raw_select_sql, True, dialect=self.dialect) or (inner_union_ast.sql(sg_d).strip() if isinstance(inner_union_ast, sqlglot_exp.Expr) else None)
            sub_alias = v.joins[0].alias or cte_name
        else:
            from_node = q_ast.args.get("from_") or q_ast.args.get("from")
            if not isinstance(from_node, sqlglot_exp.From) or not isinstance(from_node.this, sqlglot_exp.Subquery):
                return None
            sub_node = from_node.this
            inner_union_ast = sub_node.this
            inner_union_sql = _extract_verbatim_cte_or_subquery_sql(v.raw_select_sql, False, dialect=self.dialect) or (inner_union_ast.sql(sg_d).strip() if isinstance(inner_union_ast, sqlglot_exp.Expr) else None)
            if sub_node.alias:
                sub_alias = sub_node.alias

        if not inner_union_sql or not isinstance(inner_union_ast, sqlglot_exp.SetOperation):
            return None

        ops, branch_sqls = _extract_set_op_branches_from_ast(inner_union_ast, inner_union_sql, dialect=self.dialect)
        if not ops or any(op != "UNION ALL" for op in ops):
            return None

        branch_specs: List[ViewSpec] = []
        for idx_b, b_sql in enumerate(branch_sqls):
            try:
                bs = _parse_single_create_view_stmt(
                    f"CREATE VIEW __uall_b_{idx_b} AS {b_sql}",
                    known_tables=set(self._schemas_lower.keys()),
                    dialect=self.dialect,
                )
            except Exception:
                return None
            if (
                bs.has_cte
                or bs.has_window_func
                or bs.has_compound_set_op
                or bs.has_top_level_distinct
                or bs.has_limit_or_order
                or bs.has_subquery_in_from
                or len(bs.joins) != 1
                or bs.group_by_cols
                or any(it.is_aggregate for it in bs.select_items)
                or bs.base_table.lower() not in self._schemas_lower
            ):
                return None
            filters = (bs.where_clause, *(it.raw_expr for it in bs.select_items))
            if any(f and _has_subquery_ast(f, dialect=self.dialect) for f in filters):
                return None  # writes to the subquery's tables would go unseen
            branch_specs.append(bs)

        return (inner_union_sql, sub_alias, tuple(branch_specs))

    def _can_use_union_all_agg_algebraic(self) -> bool:
        return self._extract_union_all_agg_metadata() is not None

    def _extract_window_partition_keys(self) -> Optional[Tuple[str, ...]]:
        """Return common `PARTITION BY` expressions when a window query can use Tier 2 partition scoping."""
        v = self.view
        if (
            not v.has_window_func
            or v.has_cte
            or v.has_compound_set_op
            or v.has_limit_or_order
            or v.has_subquery_in_from
            or v.has_top_level_distinct
            or v.has_distinct_on
            or v.having_clause
            or v.group_by_cols
            or any(it.is_aggregate for it in v.select_items)
        ):
            return None
        if any(j.join_type not in ("FROM", "INNER JOIN") for j in v.joins):
            return None
        if v.where_clause and _has_subquery_ast(v.where_clause, dialect=self.dialect):
            return None

        sg_d = _sqlglot_dialect(self.dialect)
        # Disallow named WINDOW definitions (e.g. `OVER w`) unless all partitions are inline.
        try:
            q_ast = parse_sql_ast(v.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        if not isinstance(q_ast, sqlglot_exp.Select) or q_ast.args.get("windows"):
            return None

        window_partitions: List[List[Tuple[str, str]]] = []
        for it in v.select_items:
            if _has_subquery_ast(it.raw_expr, dialect=self.dialect):
                return None
            try:
                it_ast = parse_sql_ast(it.raw_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return None
            for win in it_ast.find_all(sqlglot_exp.Window):
                part_exprs = list(win.args.get("partition_by") or ())
                if not part_exprs:
                    return None
                cur_parts: List[Tuple[str, str]] = []
                for pe in part_exprs:
                    pe_sql = pe.sql(dialect=sg_d)
                    if _has_subquery_ast(pe_sql, dialect=self.dialect):
                        return None
                    # Normalize canonical key so `t.col` and `col` or case differences align
                    if isinstance(pe, sqlglot_exp.Column):
                        res = self._resolve_ast_col_to_table(pe, self._alias_to_table_map())
                        key = f"{res[0].lower()}.{res[1].lower()}" if res else pe_sql.strip().lower()
                    else:
                        key = pe_sql.strip().lower()
                    cur_parts.append((key, pe_sql))
                window_partitions.append(cur_parts)

        if not window_partitions:
            return None

        common_keys = set(k for k, _ in window_partitions[0])
        for wp in window_partitions[1:]:
            common_keys &= {k for k, _ in wp}
        if not common_keys:
            return None

        result: List[str] = []
        seen: Set[str] = set()
        for key, pe_sql in window_partitions[0]:
            if key in common_keys and key not in seen:
                seen.add(key)
                result.append(pe_sql)
        return tuple(result) if result else None

    def _tier2_scope_exprs(self) -> Tuple[str, ...]:
        if self._alg_mode == "window_partition":
            return self._extract_window_partition_keys() or ()
        return self._effective_group_by_exprs

    def _select_strategy_and_mode(self) -> Tuple[MaintenanceStrategy, str]:
        # First: no limitation code lifts it, so the float default below (whose
        # remedies are opt-in codes) must not be reported in its place.
        self._enforce_nonstandard_statistics_refusal()
        self._refuse_conflicting_float_columns()
        self._refuse_plan_dependent_float_by_default()
        strategy, mode = self._select_strategy_and_mode_unchecked()
        if (
            strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC
            and (self._float_relaxed_requested() or self._float_refresh_requested())
            and self._order_sensitive_float_items()
        ):
            # Relaxed mode that still ends in a full refresh stores the
            # original query's result with the same derived column types:
            # the same type-provability guard applies.
            self._refuse_unprovable_float_refresh_types()
        return strategy, mode

    def _select_strategy_and_mode_unchecked(self) -> Tuple[MaintenanceStrategy, str]:
        if self._exact_full_refresh_fallback() is not None:
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        if self._float_refresh_required():
            # Exact default for floating-point order-sensitive aggregates:
            # re-run the view's own query (full refresh). A scoped refresh is
            # only equivalent when restricting the query to the affected
            # groups provably cannot change the row order of the remaining
            # rows; no shape is proven yet (a WHERE + index plan restricted
            # to one group reorders rows: measured 1.5 vs 2.0), so every
            # shape uses the full refresh.
            self._refuse_plan_dependent_float_order()
            self._refuse_unprovable_float_refresh_types()
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        strategy, mode = self._natural_strategy_and_mode()
        if self._key_collation_fallback_reason(strategy, mode):
            # Exact by construction; announced by _fallback_diagnostics.
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        if self._sqlite_fk_cascade_join_reason(strategy, mode) and not self._sqlite_fk_cascade_rebuild_supported(
            strategy, mode
        ):
            # Exact by construction; announced by _fallback_diagnostics. (A
            # Tier 1 join instead keeps its algebraic triggers and rebuilds in
            # the cascade parents' AFTER UPDATE/DELETE triggers only.)
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        return strategy, mode

    def _sqlite_fk_cascade_join_reason(
        self, strategy: MaintenanceStrategy, mode: str
    ) -> Optional[str]:
        """Why SQLite FK referential actions make plain incremental join
        maintenance of this view inexact (``None`` when they do not); see
        ``_sqlite_fk_cascade_coupling``."""
        coupling = self._sqlite_fk_cascade_coupling(strategy, mode)
        return coupling[0] if coupling is not None else None

    def _sqlite_fk_cascade_coupling(
        self, strategy: MaintenanceStrategy, mode: str
    ) -> Optional[Tuple[str, Tuple[str, ...], Tuple[Tuple[str, Tuple[str, ...]], ...]]]:
        """On SQLite, foreign-key referential actions (``ON UPDATE/DELETE``
        ``CASCADE``, ``SET NULL``, ``SET DEFAULT``) execute after the parent row
        changes but before the parent table's ``AFTER`` trigger fires. When a
        cascading FK path connects two join occurrences of an algebraic (Tier 1)
        join view (directly or transitively through intermediate tables) -- or
        a self-``INNER``/``CROSS`` join over a self-referencing cascading FK --
        the parent's incremental join delta observes the post-cascade rows of
        the other occurrence and double-counts or drops rows (while Tier 2
        self-joins would silently emit full-refresh triggers).

        The path search is event-aware: an ``UPDATE`` of a table fires only the
        ``ON UPDATE`` actions of the FKs referencing it and a ``DELETE`` only
        the ``ON DELETE`` actions; ``ON DELETE CASCADE`` deletes the child rows
        (a ``DELETE`` of the child) and every other cascading action updates
        them (an ``UPDATE`` of the child, whose own ``ON UPDATE`` actions may
        fire in turn). An unrecognised action fires on both events and yields
        both (fail closed).

        Returns ``(reason, cascade_parents, rebuild_events)``: the
        cascade-ancestor source tables (in join order) whose ``AFTER UPDATE``
        and/or ``AFTER DELETE`` triggers can be wrong, and for each of them the
        events (``UPDATE``/``DELETE``) that can cascade into another join
        occurrence; ``None`` when no such coupling exists. Single-table views,
        ``union_all_agg``/``setop`` (whose branches are always single-table),
        ``LEFT``/``RIGHT``/``FULL`` outer joins (handled by Tier 2), joins over
        unrelated FKs, and ``NO ACTION``/``RESTRICT`` FKs are unaffected.
        """
        if self.dialect != Dialect.SQLITE or len(self.view.joins) < 2:
            return None
        if strategy == MaintenanceStrategy.ALGEBRAIC_DELTA:
            pass
        elif (
            strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA
            and mode == "single"
            and all(j.join_type.upper() in ("FROM", "INNER JOIN", "JOIN", "CROSS JOIN") for j in self.view.joins)
            and len({j.table_name.lower() for j in self.view.joins}) < len(self.view.joins)
        ):
            pass
        else:
            return None

        children_of: Dict[str, Dict[str, Tuple[str, ...]]] = {}
        unknown_target_children: Dict[str, Tuple[str, ...]] = {}
        for tbl_low, ts in self._schemas_lower.items():
            if ts.fk_cascade_edges:
                for parent_low, acts in ts.fk_cascade_edges:
                    if parent_low:
                        children_of.setdefault(parent_low, {})[tbl_low] = acts
                    else:
                        unknown_target_children[tbl_low] = acts
            elif ts.fk_cascade_actions:
                # Manually constructed TableSchema with fk_cascade_actions but
                # no target table recorded: fail closed (its parent may be any
                # table, so it counts as a child of every table).
                unknown_target_children[tbl_low] = ts.fk_cascade_actions
        if not children_of and not unknown_target_children:
            return None

        def _child_events(acts: Tuple[str, ...], event: str) -> Set[str]:
            out: Set[str] = set()
            for act in acts:
                fired = _SQLITE_FK_ACTION_EFFECTS.get(act)
                if fired is None:
                    out.update(_SQLITE_FK_EVENTS)  # unrecognised: fail closed
                elif fired[0] == event:
                    out.add(fired[1])
            return out

        def _edges(cur_t: str) -> List[Tuple[str, Tuple[str, ...]]]:
            edges = dict(unknown_target_children)
            edges.update(children_of.get(cur_t, {}))
            return sorted(edges.items())

        joins = self.view.joins
        coupled: List[str] = []
        parents: List[str] = []
        events_of: Dict[str, List[str]] = {}
        seen_pairs: Set[Tuple[str, str]] = set()
        for idx_p, j_p in enumerate(joins):
            p_low = j_p.table_name.lower()
            for start_ev in _SQLITE_FK_EVENTS:
                # Shortest-path BFS over (table, event) states from (p_low,
                # start_ev) along 1+ firing cascading FK edges; path_to[t] =
                # the (child_low, edge_actions) hops of the first path to t.
                path_to: Dict[str, List[Tuple[str, Tuple[str, ...]]]] = {}
                seen_states: Set[Tuple[str, str]] = set()
                queue: List[Tuple[str, str, List[Tuple[str, Tuple[str, ...]]]]] = [(p_low, start_ev, [])]
                q_i = 0
                while q_i < len(queue):
                    cur_t, cur_ev, cur_path = queue[q_i]
                    q_i += 1
                    for nxt_low, nxt_acts in _edges(cur_t):
                        for nxt_ev in sorted(_child_events(nxt_acts, cur_ev)):
                            if (nxt_low, nxt_ev) in seen_states:
                                continue
                            seen_states.add((nxt_low, nxt_ev))
                            nxt_path = cur_path + [(nxt_low, nxt_acts)]
                            path_to.setdefault(nxt_low, nxt_path)
                            queue.append((nxt_low, nxt_ev, nxt_path))
                for idx_c, j_c in enumerate(joins):
                    if idx_c == idx_p:
                        continue
                    c_low = j_c.table_name.lower()
                    if c_low not in path_to:
                        continue
                    if j_p.table_name not in parents:
                        parents.append(j_p.table_name)
                    p_events = events_of.setdefault(j_p.table_name, [])
                    if start_ev not in p_events:
                        p_events.append(start_ev)
                    pair = (p_low, c_low)
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    parts = [j_p.table_name]
                    for hop_t, hop_acts in path_to[c_low]:
                        hop_ts = self._schemas_lower.get(hop_t)
                        hop_name = hop_ts.name if hop_ts is not None else hop_t
                        act_s = ", ".join(hop_acts) if hop_acts else "FK action"
                        parts.append(f"{hop_name} ({act_s})")
                    coupled.append(" -> ".join(parts))
        if not coupled:
            return None
        reason = (
            "SQLite runs foreign-key referential actions ("
            + "; ".join(coupled)
            + ") before the parent table's AFTER trigger, so incremental join deltas between "
            "linked sources observe post-cascade rows and would double-count or miss changes"
        )
        rebuild_events = tuple(
            (t, tuple(ev for ev in _SQLITE_FK_EVENTS if ev in events_of[t])) for t in parents
        )
        return reason, tuple(parents), rebuild_events

    def _sqlite_fk_cascade_rebuild_supported(self, strategy: MaintenanceStrategy, mode: str) -> bool:
        """Whether a cascade-coupled view keeps Tier 1 and rebuilds only in its
        cascade parents' ``AFTER UPDATE``/``AFTER DELETE`` triggers.

        SQLite runs a parent row change, then its FK actions (and the cascaded
        rows' own triggers), then the parent's ``AFTER`` trigger, so rebuilding
        there from the current state is exact by construction whatever the
        child triggers did in between; parent ``INSERT``s never cascade and
        child writes without a cascade are ordinary Tier 1 deltas. This needs
        the plan's own population statements to be legal in a trigger body:
        the Tier 1 join compiler populates with one ``INSERT ... SELECT`` over
        the base tables (never a statement-level ``WITH``, which SQLite rejects
        in triggers; checked again when the triggers are emitted). Every other
        coupled shape (the Tier 2 self-join) falls back to a full refresh on
        every write."""
        return strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and mode == "join" and not self.view.has_cte

    def _sqlite_fk_cascade_rebuild_tables(self) -> Tuple[str, ...]:
        """Source tables of this plan whose SQLite ``AFTER UPDATE``/``AFTER
        DELETE`` triggers rebuild the whole view (see
        ``_sqlite_fk_cascade_rebuild_supported``); empty when none do."""
        if self.dialect != Dialect.SQLITE or not self._sqlite_fk_cascade_rebuild_supported(
            self.strategy, self._alg_mode
        ):
            return ()
        coupling = self._sqlite_fk_cascade_coupling(self.strategy, self._alg_mode)
        return coupling[1] if coupling is not None else ()

    def _sqlite_fk_cascade_rebuild_events(self) -> Dict[str, Tuple[str, ...]]:
        """For each source table (lower-cased) in
        ``_sqlite_fk_cascade_rebuild_tables``, the events (``UPDATE``,
        ``DELETE``) whose ``AFTER`` trigger rebuilds the view: those that can
        cascade into another join occurrence (see
        ``_sqlite_fk_cascade_coupling``). The other event keeps its algebraic
        body."""
        if self.dialect != Dialect.SQLITE or not self._sqlite_fk_cascade_rebuild_supported(
            self.strategy, self._alg_mode
        ):
            return {}
        coupling = self._sqlite_fk_cascade_coupling(self.strategy, self._alg_mode)
        return {t.lower(): evs for t, evs in coupling[2]} if coupling is not None else {}

    def _distinct_keeps_group_key(self) -> bool:
        """Whether every GROUP BY expression is also a plain select item, so the
        one row each group yields differs from every other group's row and
        ``SELECT DISTINCT`` removes nothing. Otherwise rows of different groups
        can collide and only a full evaluation de-duplicates them."""
        items = []
        for it in self.view.select_items:
            if it.is_aggregate:
                continue
            try:
                items.append(parse_sql_ast(it.raw_expr, dialect=self.dialect))
            except sqlglot.errors.SqlglotError:
                return False
        for g in self._effective_group_by_exprs:
            try:
                group = parse_sql_ast(g, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return False
            if not any(_same_group_expr(group, item) for item in items):
                return False
        return True

    def _natural_strategy_and_mode(self) -> Tuple[MaintenanceStrategy, str]:
        if self.view.has_distinct_on:
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        win_part_keys = self._extract_window_partition_keys()
        if self.dialect == Dialect.SQLITE and not self.engine_version.supports_sqlite_upsert:
            v = self.view
            has_any_agg = any(it.is_aggregate for it in v.select_items)
            if (
                has_any_agg
                and v.group_by_cols
                and not v.has_cte
                and not v.has_window_func
                and not v.has_compound_set_op
                and (not v.has_top_level_distinct or self._distinct_keeps_group_key())
                and not v.has_limit_or_order
                and not v.has_subquery_in_from
            ):
                return MaintenanceStrategy.GROUP_SCOPED_DELTA, "single"
            if win_part_keys:
                return MaintenanceStrategy.GROUP_SCOPED_DELTA, "window_partition"
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        if self._can_use_single_table_algebraic():
            return MaintenanceStrategy.ALGEBRAIC_DELTA, "single"
        if self._can_use_join_algebraic():
            return MaintenanceStrategy.ALGEBRAIC_DELTA, "join"
        if self._can_use_zset_setop():
            return MaintenanceStrategy.ALGEBRAIC_DELTA, "setop"
        if self._can_use_zset_distinct():
            return MaintenanceStrategy.ALGEBRAIC_DELTA, "distinct"
        if self._can_use_zset_projection():
            return MaintenanceStrategy.ALGEBRAIC_DELTA, "projection"
        if self._can_use_union_all_agg_algebraic():
            return MaintenanceStrategy.ALGEBRAIC_DELTA, "union_all_agg"

        v = self.view
        has_any_agg = any(it.is_aggregate for it in v.select_items)
        if (
            has_any_agg
            and v.group_by_cols
            and not v.has_cte
            and not v.has_window_func
            and not v.has_compound_set_op
            # Per-group recompute does not de-duplicate rows of different groups.
            and (not v.has_top_level_distinct or self._distinct_keeps_group_key())
            and not v.has_limit_or_order
            and not v.has_subquery_in_from
        ):
            return MaintenanceStrategy.GROUP_SCOPED_DELTA, "single"
        if win_part_keys:
            return MaintenanceStrategy.GROUP_SCOPED_DELTA, "window_partition"

        return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"

    def _refuse_read_columns_differing_only_in_case(self) -> None:
        """A PostgreSQL table can hold columns that differ only in case (`"G"`
        and `g`). Names are emitted with their catalog spelling, but maintenance
        resolves a column of a source case-insensitively, so a view that reads
        either one of that table (by name, or through ``*``/``t.*``) could be
        maintained from the other one: refused, never maintained from the wrong
        column. A view that reads neither is unaffected, and so is one that reads
        a same-named column of ANOTHER table or only counts rows (``COUNT(*)``
        reads no column). (MySQL/MariaDB and SQLite columns are
        case-insensitive: the catalog itself rejects such a table.)"""
        if self.dialect != Dialect.POSTGRES or not self.view.raw_select_sql:
            return
        reads, stars = _columns_read_per_table(
            parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect),
            {name: {c.name.lower() for c in ts.columns.values()} for name, ts in self._schemas_lower.items()},
        )
        for rel in view_relations(self.view.raw_select_sql, self.dialect):
            ts = self._schemas_lower.get(rel.lower())
            if ts is None:
                continue
            by_fold: Dict[str, Set[str]] = {}
            for col in ts.columns.values():
                by_fold.setdefault(col.name.lower(), set()).add(col.name)
            for fold, spellings in by_fold.items():
                if len(spellings) > 1 and (rel.lower() in stars or fold in reads.get(rel.lower(), ())):
                    shown = ", ".join('"' + n.replace('"', '""') + '"' for n in sorted(spellings))
                    first = sorted(spellings)[0]
                    raise UnsupportedMaterializedViewError(
                        f"View '{self.logical_view_name}' reads \"{ts.name}\", whose columns {shown} differ only in "
                        f"case: matview identifies columns case-insensitively, so it could maintain the view from "
                        f"the wrong one. Rename all but one of them (ALTER TABLE \"{ts.name}\" RENAME COLUMN "
                        f"\"{first}\" TO \"{first.lower()}_{len(spellings)}\", or another name differing in more "
                        f"than case)."
                    )

    def _validate_schema_and_view(self) -> None:
        v = self.view
        self._refuse_sqlite_ungrouped_columns()  # first: it supersedes the simple-column check below on SQLite
        self._refuse_sqlite_double_quoted_strings()  # before the checks below read the word as a column
        self._refuse_sqlite_unnamed_star_columns()
        self._refuse_having_on_spelling_variant_key()
        if not v.referenced_tables:
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}' does not reference any known base tables: its FROM clause has no "
                f"table, or only table-valued functions of constants or materialized views, so there is nothing to "
                f"maintain. Remedy: keep it a plain VIEW, or read at least one base table (for example join the "
                f"function to a table)."
            )
        for t_name in v.referenced_tables:
            if t_name.lower() not in self._schemas_lower:
                raise ValueError(
                    f"Base table {t_name!r} referenced by view {self.logical_view_name!r} was not found in schema."
                )

        if self.dialect == Dialect.POSTGRES:
            self._enforce_pg_no_whole_row_or_system_columns()
            self._enforce_pg_no_stable_or_session_dependent_exprs()
            self._refuse_read_columns_differing_only_in_case()

        if (
            len(v.joins) == 1
            and not v.has_cte
            and not v.has_subquery_in_from
            and not v.has_compound_set_op
            and self.primary_schema is not None
        ):
            assert self.primary_schema is not None
            col_map = {k.lower(): v for k, v in self.primary_schema.columns.items()}
            for g_expr in self._effective_group_by_exprs:
                if _is_simple_column_expr(g_expr.strip(), dialect=self.dialect):
                    g_col = _unquote_ident(g_expr, dialect=self.dialect)
                    if g_col.lower() not in col_map and not self._is_implicit_sqlite_rowid(g_col):
                        raise ValueError(
                            f"GROUP BY column {g_col!r} does not exist on table {self.primary_schema.name!r}"
                        )
            grp_exprs_lower = {g.strip().lower() for g in self._effective_group_by_exprs}
            grp_cols_lower = {_unquote_ident(g, dialect=self.dialect).lower() for g in self._effective_group_by_exprs}
            has_any_agg = any(it.is_aggregate for it in self._working_select_items)
            # A column outside the GROUP BY is well defined when the grouped
            # columns include the table's whole primary key: one row per group.
            pk_cols = {c.lower() for c in self.primary_schema.effective_pk_columns()}
            key_determines_row = bool(pk_cols) and pk_cols <= grp_cols_lower
            for item in self._working_select_items:
                if not item.is_aggregate:
                    if item.source_col is not None and _is_simple_column_expr(item.raw_expr.strip(), dialect=self.dialect):
                        if item.source_col.lower() not in col_map:
                            raise ValueError(
                                f"Selected column {item.source_col!r} does not exist on table {self.primary_schema.name!r}"
                            )
                        if (
                            has_any_agg
                            and not key_determines_row
                            and not self._view_has_grouping_sets()
                            and item.source_col.lower() not in grp_cols_lower
                            and item.raw_expr.strip().lower() not in grp_exprs_lower
                        ):
                            raise ValueError(
                                f"Non-aggregated column {item.source_col!r} must appear in GROUP BY clause"
                            )
                elif item.arg_expr and _is_simple_column_expr(item.arg_expr.strip(), dialect=self.dialect):
                    col_ident = _unquote_ident(item.arg_expr, dialect=self.dialect)
                    if col_ident.lower() not in col_map and not self._is_implicit_sqlite_rowid(col_ident):
                        raise ValueError(
                            f"Aggregate argument column {col_ident!r} does not exist on table {self.primary_schema.name!r}"
                        )

        self._validate_user_indexes()

    def _exposed_view_columns(self) -> List[str]:
        if len(self.view.select_items) == 1 and self.view.select_items[0].raw_expr.strip() == "*":
            cols: List[str] = []
            for j in self.view.joins or []:
                t_schema = self._schemas_lower.get(j.table_name.lower())
                if t_schema:
                    for c_def in t_schema.star_columns():
                        if c_def.name not in cols:
                            cols.append(c_def.name)
            if not cols and self.primary_schema:
                for c_def in self.primary_schema.star_columns():
                    cols.append(c_def.name)
            return cols
        return [item.alias for item in self.view.select_items]

    def _parse_user_index_col_info(
        self, col_spec: str, exposed_lower: Optional[Set[str]] = None
    ) -> Tuple[Optional[str], List[str], Optional[sqlglot_exp.Expr]]:
        """Parse a user index key spec via sqlglot AST.

        Returns ``(simple_col_name, referenced_col_names, parsed_ast)`` where
        ``simple_col_name`` is non-None when the key targets a single column
        (with optional COLLATE / ASC / DESC / NULLS FIRST|LAST) and None for
        expression keys.
        """
        s = col_spec.strip()
        if not s:
            return None, [], None
        if exposed_lower is not None and s.lower() in exposed_lower:
            return s, [s], sqlglot_exp.Column(this=sqlglot_exp.to_identifier(s, quoted=True))
        try:
            parsed = _parse_index_col_ast(s, self.dialect)
        except sqlglot.errors.SqlglotError:
            return None, [], None
        inner = parsed
        while isinstance(inner, (sqlglot_exp.Ordered, sqlglot_exp.Collate, sqlglot_exp.Paren)) and inner.this is not None:
            inner = inner.this
        if isinstance(inner, sqlglot_exp.Column) and inner.name and not inner.table:
            return inner.name, [inner.name], parsed
        refs = [c.name for c in inner.find_all(sqlglot_exp.Column) if c.name and not c.table]
        return None, refs, parsed

    def _extract_index_col_base_ident(self, col_spec: str) -> str:
        exposed_lower = {c.lower() for c in self._exposed_view_columns()}
        simple_col, refs, _ = self._parse_user_index_col_info(col_spec, exposed_lower)
        if simple_col is not None:
            return simple_col
        if refs:
            return refs[0]
        return _unquote_ident(_strip_key_ordering_and_collation(col_spec, self.dialect), dialect=self.dialect)

    def _validate_user_indexes(self) -> None:
        if not self.user_indexes:
            return
        exposed = self._exposed_view_columns()
        exposed_lower = {c.lower() for c in exposed}

        for idx_spec in self.user_indexes:
            if idx_spec.target_view is not None:
                t_low = idx_spec.target_view.lower()
                valid_targets = {
                    self.logical_view_name.lower(),
                    self.db_view_name.lower(),
                    self._backing_table_name().lower(),
                    f"__matview_{self.logical_view_name.lower()}",
                    f"__matview_store_{self.logical_view_name.lower()}",
                }
                if t_low not in valid_targets:
                    raise ValueError(
                        f"Index target {idx_spec.target_view!r} does not match view {self.logical_view_name!r}"
                    )
            if not idx_spec.columns:
                raise ValueError(f"Index on view '{self.logical_view_name}' must specify at least one column.")
            for col_spec in idx_spec.columns:
                simple_col, referenced_cols, parsed = self._parse_user_index_col_info(col_spec, exposed_lower)
                if simple_col is not None:
                    if simple_col.lower() not in exposed_lower:
                        raise ValueError(
                            f"Index on view '{self.logical_view_name}' references unknown column "
                            f"{simple_col!r}. Available view columns: {exposed}"
                        )
                    continue
                if parsed is None:
                    raise ValueError(
                        f"Index expression {col_spec!r} on view '{self.logical_view_name}' "
                        f"could not be parsed. Available view columns: {exposed}"
                    )
                for col_ref in referenced_cols:
                    if col_ref.lower() not in exposed_lower:
                        raise ValueError(
                            f"Index expression {col_spec!r} on view '{self.logical_view_name}' "
                            f"references unknown column {col_ref!r}. Available view columns: {exposed}"
                        )
                if not referenced_cols:
                    raise ValueError(
                        f"Index expression {col_spec!r} on view '{self.logical_view_name}' "
                        f"does not reference any view column. Available view columns: {exposed}"
                    )

    # InnoDB indexes TEXT/BLOB columns only by a prefix; 191 characters of
    # utf8mb4 keep four such key parts within the 3072-byte key limit.
    _MYSQL_KEY_PREFIX_CHARS = 191

    def _mysql_prefixed_key_part(self, column: str) -> Optional[str]:
        """``col(191)`` for a MySQL/MariaDB column stored with a bound TEXT or
        BLOB type (it has no index without a prefix), else None."""
        if self.dialect != Dialect.MYSQL:
            return None
        bound = self._bound_output_type(column)
        head = bound.split("(")[0].split()[0].upper() if bound else ""
        if head not in ("TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT", *_MYSQL_PREFIX_ONLY_TYPES):
            return None
        return f"{self._q(column)}({self._MYSQL_KEY_PREFIX_CHARS})"

    def _mysql_zero_width_column(self, column: str) -> bool:
        """True for a MySQL/MariaDB output column of a zero-length string type (``VARBINARY(0)``, what the
        server reports for the literal NULL): it cannot be indexed (error 1167)."""
        if self.dialect != Dialect.MYSQL:
            return False
        bound = self._bound_output_type(column)
        tt = parse_type_text(bound, Dialect.MYSQL) if bound else None
        return (
            tt is not None and tt.params is not None and len(tt.params) == 1 and tt.params_are_ints
            and tt.head_words in _MYSQL_ZERO_WIDTH_TYPE_WORDS and tt.param_int(0) == 0
        )

    def _indexed_column_names_lower(self, auto_group_cols: Sequence[str] = ()) -> Set[str]:
        out: Set[str] = {c.lower() for c in auto_group_cols}
        for idx_spec in self.user_indexes:
            for col_spec in idx_spec.columns:
                base_c = self._extract_index_col_base_ident(col_spec)
                out.add(base_c.lower())
        return out

    def _build_aux_dist_index_ddls(
        self,
        aux_tbl: str,
        item_alias: str,
        aux_pk_cols: Sequence[str],
        has_group_cols: bool = True,
        val_col: str = "__val",
    ) -> Tuple[List[str], List[str]]:
        """Create optimal secondary indexes on `__matview_dist_*` auxiliary tables."""
        ddls: List[str] = []
        names: List[str] = []
        p = self.object_prefix if self.object_prefix else "__matview_"
        log_vname = self.logical_view_name
        alias_tag = _sanitize_ident(item_alias)

        # Normalize PK columns (may be quoted); strip leading group col and trailing __val
        clean_pk = [_unquote_ident(c, dialect=self.dialect) for c in aux_pk_cols]
        grp_cols = [c for c in clean_pk if c.lower() not in (val_col.lower(), "__mv_pk", "__mv_global_id")]

        # Index trailing group columns for multi-column GROUP BY auxiliary tables.
        if has_group_cols and len(grp_cols) > 1:
            for idx_pos, g_col in enumerate(grp_cols[1:], start=2):
                g_idx_name = self._bounded_ident(
                    f"{p}idx_",
                    f"{log_vname}__dist_{alias_tag}_{_sanitize_ident(g_col)}",
                    f"__g{idx_pos}",
                )
                if g_idx_name not in names:
                    ddls.append(
                        build_create_index_sql(
                            g_idx_name,
                            aux_tbl,
                            [self._q(g_col)],
                            dialect=self.dialect,
                            allow_qualified=False,
                        )
                    )
                    names.append(g_idx_name)

        # PostgreSQL maintenance probes DISTINCT auxiliary rows by the group
        # columns and __val, already the composite primary-key prefix. A
        # standalone __val index adds write amplification without serving any
        # generated lookup. Other engines retain it for global value lookups.
        if self.dialect != Dialect.POSTGRES and val_col.lower() not in {c.lower() for c in clean_pk[:1]}:
            v_idx_name = self._bounded_ident(
                f"{p}idx_",
                f"{log_vname}__dist_{alias_tag}",
                "__val",
            )
            if v_idx_name not in names:
                ddls.append(
                    build_create_index_sql(
                        v_idx_name,
                        aux_tbl,
                        [self._q(val_col)],
                        dialect=self.dialect,
                        allow_qualified=False,
                    )
                )
                names.append(v_idx_name)
        return ddls, names

    def _alias_to_table_map(self) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        if self.view.base_table:
            mapping[self.view.base_table.lower()] = self.view.base_table
        for j in self.view.joins:
            if j.table_name:
                mapping[j.table_name.lower()] = j.table_name
                if j.alias:
                    mapping[j.alias.lower()] = j.table_name
        return mapping

    def _resolve_ast_col_to_table(
        self,
        col_node: sqlglot_exp.Column,
        alias_map: Dict[str, str],
    ) -> Optional[Tuple[str, str]]:
        c_name = col_node.name
        if not c_name:
            return None
        tbl_hint = col_node.table.lower() if col_node.table else ""
        if tbl_hint:
            actual = alias_map.get(tbl_hint)
            if actual and actual.lower() in self._schemas_lower:
                col_def = self._schemas_lower[actual.lower()].columns.get(c_name)
                if col_def is None:
                    for k, v in self._schemas_lower[actual.lower()].columns.items():
                        if k.lower() == c_name.lower():
                            col_def = v
                            break
                if col_def is not None:
                    return (self._schemas_lower[actual.lower()].name, col_def.name)
            return None
        for tbl_name in self.view.referenced_tables:
            ts = self._schemas_lower.get(tbl_name.lower())
            if ts is None:
                continue
            for col_def in ts.columns.values():
                if col_def.name.lower() == c_name.lower():
                    return (ts.name, col_def.name)
        return None

    def _auto_backing_extra_index_cols(
        self,
        excluded_leading_cols: Sequence[str] = (),
    ) -> List[str]:
        """Identify projected group, join-key, or partition columns for auto-indexing on backing table."""
        excluded_low = {c.lower() for c in excluded_leading_cols if c}
        # Map lowercase base column references (tbl.col and unqualified col) -> user alias
        expr_to_alias: Dict[str, str] = {}
        for it in self.view.select_items:
            if it.is_aggregate:
                continue
            try:
                node = parse_sql_ast(it.raw_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                continue
            if isinstance(node, sqlglot_exp.Column) and node.name:
                if node.table:
                    expr_to_alias[f"{node.table.lower()}.{node.name.lower()}"] = it.alias
                expr_to_alias.setdefault(node.name.lower(), it.alias)

        candidates: List[str] = []
        seen_low: Set[str] = set()

        def _add_candidate(raw_expr: str) -> None:
            try:
                node = parse_sql_ast(raw_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return
            if isinstance(node, sqlglot_exp.Column) and node.name:
                key = f"{node.table.lower()}.{node.name.lower()}" if node.table else node.name.lower()
                alias = expr_to_alias.get(key) or expr_to_alias.get(node.name.lower())
                if self.dialect == Dialect.MYSQL:
                    src = self._key_resolver_by_alias()(node)
                    if src is not None and type_head_word(src.data_type or "", Dialect.MYSQL) in _MYSQL_UNINDEXABLE_LOB_TYPES:
                        return  # MySQL cannot index it (error 1170)
                if alias and alias.lower() not in excluded_low and alias.lower() not in seen_low:
                    seen_low.add(alias.lower())
                    candidates.append(alias)

        for g in self.view.group_by_cols:
            _add_candidate(g)
        for j in self.view.joins:
            if not j.on_condition:
                continue
            try:
                on_ast = parse_sql_ast(j.on_condition, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                continue
            for eq in on_ast.find_all(sqlglot_exp.EQ):
                if isinstance(eq.left, sqlglot_exp.Column):
                    _add_candidate(eq.left.sql())
                if isinstance(eq.right, sqlglot_exp.Column):
                    _add_candidate(eq.right.sql())
        if self.view.has_window_func:
            for it in self.view.select_items:
                try:
                    ast_it = parse_sql_ast(it.raw_expr, dialect=self.dialect)
                except sqlglot.errors.SqlglotError:
                    continue
                for win in ast_it.find_all(sqlglot_exp.Window):
                    for part_e in (win.args.get("partition_by") or ()):
                        if isinstance(part_e, sqlglot_exp.Column):
                            _add_candidate(part_e.sql())
        return candidates

    def _index_key(self, column: str, quoted: str) -> str:
        """The key part of an index on the stored column ``column`` (``quoted`` is its quoted name). On SQLite a column
        the reader reads other than as stored (``_sqlite_read_as``) is indexed as that expression: a filter or an
        ordering on the reader view is one on ``+c`` or ``CAST(c AS REAL)``, which the index of the bare column cannot
        serve and an index on the expression serves for ``=``, ranges, ``ORDER BY`` and ``MIN``/``MAX`` (measured,
        SQLite 3.46 and 3.54)."""
        read_as = self._sqlite_read_as(column, quoted) if self.dialect == Dialect.SQLITE else None
        return quoted if read_as is None else f"({read_as})"

    def _build_all_index_ddls(
        self,
        mv_table: str,
        auto_group_cols: Sequence[str] = (),
        has_pk_on_group_cols: bool = False,
        backing_col_map: Optional[Dict[str, str]] = None,
        unique_group_nulls_not_distinct: bool = False,
        extra_auto_index_cols: Sequence[str] = (),
    ) -> Tuple[List[str], List[str]]:
        ddls: List[str] = []
        names: List[str] = []
        p = self.object_prefix if self.object_prefix else "__matview_"
        log_vname = self.logical_view_name
        covered_leading_low: Set[str] = set()
        # A group key the engine reports as the literal NULL is stored zero-width: it holds no value to look up.
        auto_group_cols = [c for c in auto_group_cols if not self._mysql_zero_width_column(c)]
        if auto_group_cols and has_pk_on_group_cols:
            covered_leading_low.add(auto_group_cols[0].lower())
        elif auto_group_cols:
            covered_leading_low.add(auto_group_cols[0].lower())
        for idx_spec in self.user_indexes:
            if idx_spec.columns:
                covered_leading_low.add(
                    self._extract_index_col_base_ident(idx_spec.columns[0]).lower()
                )

        index_key = self._index_key
        q_auto_group_cols = [index_key(c, self._q(c)) for c in auto_group_cols]
        if q_auto_group_cols and not has_pk_on_group_cols:
            idx_name = self._bounded_ident(f"{p}idx_", log_vname, "__grp")
            use_nnd = bool(unique_group_nulls_not_distinct and self.engine_version.supports_pg_nulls_not_distinct)
            prefixed = [self._mysql_prefixed_key_part(c) for c in auto_group_cols]
            if any(prefixed) and not use_nnd:
                # A non-unique lookup index: a prefix only widens the rows
                # it finds (the group's rows are matched on the whole value).
                parts = ", ".join(pf or q for pf, q in zip(prefixed, q_auto_group_cols))
                ddls.append(f"CREATE INDEX {self._q(idx_name)} ON {mv_table} ({parts});")
            else:
                ddls.append(
                    build_create_index_sql(
                        idx_name,
                        mv_table,
                        q_auto_group_cols,
                        dialect=self.dialect,
                        unique=use_nnd,
                        nulls_not_distinct=use_nnd,
                        allow_qualified=False,
                    )
                )
            names.append(idx_name)

        if len(auto_group_cols) > 1:
            for g_idx, g_col in enumerate(auto_group_cols[1:], start=2):
                sub_idx_name = self._bounded_ident(f"{p}idx_", f"{log_vname}__{_sanitize_ident(g_col)}", f"__g{g_idx}")
                if sub_idx_name not in names:
                    ddls.append(
                        build_create_index_sql(
                            sub_idx_name,
                            mv_table,
                            [index_key(g_col, self._q(g_col))],
                            dialect=self.dialect,
                            allow_qualified=False,
                        )
                    )
                    names.append(sub_idx_name)
                    covered_leading_low.add(g_col.lower())

        for extra_col in extra_auto_index_cols:
            if not extra_col or extra_col.lower() in covered_leading_low:
                continue
            covered_leading_low.add(extra_col.lower())
            extra_idx_name = self._bounded_ident(
                f"{p}idx_",
                f"{log_vname}__{_sanitize_ident(extra_col)}",
                "__auto",
            )
            if extra_idx_name not in names:
                ddls.append(
                    build_create_index_sql(
                        extra_idx_name,
                        mv_table,
                        [index_key(extra_col, self._q(extra_col))],
                        dialect=self.dialect,
                        allow_qualified=False,
                    )
                )
                names.append(extra_idx_name)

        exposed_lower = {c.lower() for c in self._exposed_view_columns()}
        backing_map_lower = {k.lower(): v for k, v in (backing_col_map or {}).items()}
        sg_d = _sqlglot_dialect(self.dialect)

        def _rewrite_index_ast_cols(node: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
            if not backing_map_lower:
                return node
            copied = node.copy()
            if isinstance(copied, sqlglot_exp.Column) and copied.name and not copied.table:
                mapped_root = backing_map_lower.get(copied.name.lower())
                if mapped_root is not None:
                    return parse_sql_ast(mapped_root, dialect=self.dialect)
            for col_n in list(copied.find_all(sqlglot_exp.Column)):
                if col_n is copied:
                    continue
                if col_n.name and not col_n.table and col_n.name.lower() in backing_map_lower:
                    repl_expr = parse_sql_ast(backing_map_lower[col_n.name.lower()], dialect=self.dialect)
                    col_n.replace(repl_expr)
            return copied

        def _explicit_nulls_clause(sql_frag: str) -> str:
            if self.dialect == Dialect.MYSQL:
                return ""
            try:
                toks = _tokenize_sql(sql_frag, read=sg_d)
            except sqlglot.errors.SqlglotError:
                return ""
            depth = 0
            for idx_t, tk in enumerate(toks):
                if tk.token_type == SQLGlotTokenType.L_PAREN:
                    depth += 1
                elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                    depth -= 1
                elif (
                    depth == 0
                    and tk.token_type != SQLGlotTokenType.IDENTIFIER
                    and tk.text.upper() == "NULLS"
                    and idx_t + 1 < len(toks)
                    and toks[idx_t + 1].token_type != SQLGlotTokenType.IDENTIFIER
                ):
                    nxt = toks[idx_t + 1].text.upper()
                    if nxt in ("FIRST", "LAST"):
                        return f" NULLS {nxt}"
            return ""

        for i, idx_spec in enumerate(self.user_indexes, 1):
            if idx_spec.name:
                raw_n = idx_spec.name
                if self.object_prefix and not raw_n.startswith(self.object_prefix):
                    idx_name = f"{self.object_prefix}{raw_n}"
                else:
                    idx_name = raw_n
                idx_name = self._bound_user_index_name(idx_name)
            else:
                col_tag = "_".join(_sanitize_ident(self._extract_index_col_base_ident(c)) for c in idx_spec.columns)
                idx_name = self._bounded_ident(f"{p}idx_", f"{log_vname}__{col_tag}", f"_{i}")

            mapped_cols: List[str] = []
            for col_spec in idx_spec.columns:
                c_mod = col_spec.strip()
                if c_mod.lower() in exposed_lower:
                    c_mod = quote_sql_identifier(c_mod, self.dialect, allow_qualified=False)
                explicit_nulls = _explicit_nulls_clause(c_mod)
                simple_col, _, parsed_col = self._parse_user_index_col_info(c_mod, exposed_lower)
                if parsed_col is not None and backing_map_lower:
                    parsed_col = _rewrite_index_ast_cols(parsed_col)
                    c_mod = parsed_col.sql(dialect=sg_d)
                    simple_col, _, parsed_col = self._parse_user_index_col_info(c_mod, None)
                if parsed_col is not None and simple_col is not None:
                    ord_node = parsed_col if isinstance(parsed_col, sqlglot_exp.Ordered) else None
                    inner_node = ord_node.this if ord_node is not None else parsed_col
                    while isinstance(inner_node, sqlglot_exp.Paren) and inner_node.this is not None:
                        inner_node = inner_node.this
                    collate_s = ""
                    if isinstance(inner_node, sqlglot_exp.Collate) and inner_node.expression is not None:
                        collate_s = f" COLLATE {inner_node.expression.sql(dialect=sg_d)}"
                    dir_s = ""
                    nulls_s = ""
                    if ord_node is not None:
                        desc_val = ord_node.args.get("desc")
                        if desc_val is True:
                            dir_s = " DESC"
                        elif desc_val is False:
                            dir_s = " ASC"
                        nulls_s = explicit_nulls
                    q_col = index_key(simple_col, quote_sql_identifier(simple_col, self.dialect, allow_qualified=False))
                    c_mod = f"{q_col}{collate_s}{dir_s}{nulls_s}"
                elif self.dialect == Dialect.MYSQL:
                    ord_node = parsed_col if isinstance(parsed_col, sqlglot_exp.Ordered) else None
                    if ord_node is not None and ord_node.this is not None:
                        desc_val = ord_node.args.get("desc")
                        dir_s = " DESC" if desc_val is True else (" ASC" if desc_val is False else "")
                        expr_part = ord_node.this.sql(dialect=sg_d).strip()
                    else:
                        dir_s = ""
                        expr_part = c_mod
                    inner1 = _unwrap_outer_parens(expr_part)
                    has_double = inner1 != expr_part and _unwrap_outer_parens(inner1) != inner1
                    if not has_double:
                        c_mod = f"(({inner1})){dir_s}"
                    else:
                        c_mod = f"{expr_part}{dir_s}"
                elif self.dialect in (Dialect.SQLITE, Dialect.POSTGRES):
                    ord_node = parsed_col if isinstance(parsed_col, sqlglot_exp.Ordered) else None
                    if ord_node is not None and ord_node.this is not None:
                        desc_val = ord_node.args.get("desc")
                        dir_s = " DESC" if desc_val is True else (" ASC" if desc_val is False else "")
                        tail_s = f"{dir_s}{explicit_nulls}"
                        expr_part = ord_node.this.sql(dialect=sg_d).strip()
                    else:
                        tail_s = ""
                        expr_part = c_mod
                    if _unwrap_outer_parens(expr_part) == expr_part:
                        c_mod = f"({expr_part}){tail_s}"
                    else:
                        c_mod = f"{expr_part}{tail_s}"
                mapped_cols.append(c_mod)

            using_method = (
                idx_spec.using_method
                if idx_spec.using_method and self.dialect in (Dialect.POSTGRES, Dialect.MYSQL)
                else None
            )
            where_clause = None
            if idx_spec.where_clause and self.dialect in (Dialect.SQLITE, Dialect.POSTGRES):
                w_mod = idx_spec.where_clause
                if backing_map_lower:
                    # An unparseable predicate raises here, as build_create_index_sql would.
                    w_mod = _rewrite_index_ast_cols(parse_sql_ast(w_mod, dialect=self.dialect)).sql(dialect=sg_d)
                where_clause = w_mod

            ddls.append(
                build_create_index_sql(
                    idx_name,
                    mv_table,
                    mapped_cols,
                    dialect=self.dialect,
                    unique=idx_spec.unique,
                    using_method=using_method,
                    where_clause=where_clause,
                    allow_qualified=False,
                )
            )
            names.append(idx_name)

        return ddls, names


    def _diagnose_tier1_selection(self) -> Tuple[str, Optional[str]]:
        mode_descriptions = {
            "single": "single-table O(1) incremental aggregates",
            "join": "multi-table INNER/CROSS JOIN O(1) delta maintenance",
            "setop": "Z-set compound set operation (UNION/INTERSECT/EXCEPT)",
            "distinct": "Z-set SELECT DISTINCT with reference counting",
            "projection": "PK-lineage projection maintenance",
            "union_all_agg": "algebraic aggregation over UNION ALL",
        }
        desc = mode_descriptions.get(self._alg_mode, "algebraic delta maintenance")
        fk_diags = self._sqlite_fk_cascade_join_diagnostics(MaintenanceStrategy.ALGEBRAIC_DELTA)
        return (f"Tier 1 algebraic delta maintenance: {desc}.", fk_diags[0].message if fk_diags else None)

    def _diagnose_tier2_fallback(self) -> Tuple[str, str]:
        if self._alg_mode == "window_partition":
            sel = "Tier 2 partition-scoped window maintenance: recomputes only the affected PARTITION BY partition(s)."
            routing = self._exact_routing_fallback_for(MaintenanceStrategy.GROUP_SCOPED_DELTA)
            if routing is not None:
                return (sel, routing.message())
            return (
                sel,
                "Window functions require recomputing sibling rows within the affected PARTITION BY partition rather than single-row O(1) deltas.",
            )
        sel = "Tier 2 group-scoped delta maintenance: recomputes only the affected GROUP BY groups."
        routing = self._exact_routing_fallback_for(MaintenanceStrategy.GROUP_SCOPED_DELTA)
        if routing is not None:
            return (sel, routing.message())
        if self.dialect == Dialect.SQLITE and not self.engine_version.supports_sqlite_upsert:
            return (sel, "SQLite version lacks UPSERT (INSERT ... ON CONFLICT) required for Tier 1 algebraic delta maintenance.")

        allowed_aggs = {
            AggFunc.COUNT_STAR, AggFunc.COUNT_COL, AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG,
            AggFunc.MIN, AggFunc.MAX, AggFunc.VAR_POP, AggFunc.VAR_SAMP, AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP, AggFunc.BIT_AND, AggFunc.BIT_OR, AggFunc.BIT_XOR,
            AggFunc.BOOL_AND, AggFunc.BOOL_OR,
        }
        for it in self._working_select_items:
            if it.is_aggregate and it.agg_func not in allowed_aggs:
                fn_name = it.agg_func.value if it.agg_func is not None else str(it.raw_expr)
                return (sel, f"Holistic aggregate function '{fn_name}' cannot be maintained algebraically with O(1) deltas.")

        for j in self.view.joins:
            if j.join_type not in ("FROM", "INNER JOIN", "CROSS JOIN"):
                return (sel, f"Non-inner join '{j.join_type}' cannot be maintained algebraically in Tier 1.")

        if not self._decomposed_ok:
            return (sel, "Compound aggregate expression could not be decomposed into algebraic components.")

        return (sel, "Query structure requires group-scoped delta recomputation rather than O(1) algebraic maintenance.")

    def _diagnose_tier3_fallback(self) -> Tuple[str, str]:
        sel = "Tier 3 atomic query sync: full atomic refresh executed on base-table mutations."
        exact_fb = self._exact_full_refresh_fallback()
        if exact_fb is not None:
            return (sel, exact_fb.message())
        fk_diags = self._sqlite_fk_cascade_join_diagnostics(MaintenanceStrategy.ATOMIC_QUERY_SYNC)
        if fk_diags:
            return (sel, fk_diags[0].message)
        if self._routes_unrecognized_to_full_refresh():
            no_rule = self._unrecognized_aggregate_full_refresh_fallback()
            if no_rule is not None:
                return (sel, no_rule.message())
        if self.view.has_window_func:
            return (sel, "Window function (e.g. ROW_NUMBER, RANK, LAG, LEAD) requires universal atomic refresh.")
        if self.view.has_cte:
            return (sel, "Common Table Expression (WITH / CTE) requires universal atomic query refresh.")
        if self.view.has_distinct_on:
            return (sel, "DISTINCT ON clause requires full query evaluation.")
        if self.view.has_limit_or_order:
            return (sel, "LIMIT or ORDER BY clause requires full query evaluation.")
        if self.view.has_compound_set_op:
            return (sel, "Compound set operation does not satisfy Tier 1 algebraic delta requirements.")
        if self.view.has_subquery_in_from:
            return (sel, "Subquery in FROM clause cannot be maintained incrementally.")
        if self.view.where_clause and _has_subquery_ast(self.view.where_clause, dialect=self.dialect):
            return (sel, "Correlated or scalar subquery in WHERE clause requires atomic refresh.")
        if any(_has_subquery_ast(it.raw_expr, dialect=self.dialect) for it in self.view.select_items):
            return (sel, "Subquery in SELECT list requires atomic refresh.")
        if not any(it.is_aggregate for it in self.view.select_items):
            return (sel, "Non-aggregate projection lacks a primary key on base table for incremental delta tracking.")
        if not self.view.group_by_cols:
            return (sel, "Global aggregation without GROUP BY could not be maintained algebraically.")
        if self.dialect == Dialect.SQLITE and not self.engine_version.supports_sqlite_upsert:
            return (sel, "SQLite version lacks UPSERT support and query does not qualify for Tier 2 group-scoped maintenance.")
        return (sel, "Query structure prevents incremental maintenance; falls back to universal atomic query sync.")

    def _collect_base_table_index_needs(
        self,
        raw_plan: MaterializedViewPlan,
    ) -> List[Tuple[str, Tuple[str, ...], str]]:
        """Collect `(table_name, columns, reason)` lookup patterns needed by maintenance triggers/backfill."""
        alias_map = self._alias_to_table_map()
        needs: List[Tuple[str, Tuple[str, ...], str]] = []
        seen_keys: Set[Tuple[str, Tuple[str, ...]]] = set()

        def _record(tbl_name: str, cols: Sequence[str], reason: str) -> None:
            clean_cols = tuple(c for c in cols if c)
            if not tbl_name or not clean_cols:
                return
            key = (tbl_name.lower(), tuple(c.lower() for c in clean_cols))
            if key in seen_keys:
                return
            seen_keys.add(key)
            needs.append((tbl_name, clean_cols, reason))

        # 1. Join ON equality lookup columns per table (crucial for Tier 1 JOIN triggers & Tier 2/3 join probes).
        for j in self.view.joins:
            if not j.on_condition:
                continue
            try:
                on_ast = parse_sql_ast(j.on_condition, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                continue
            per_tbl: Dict[str, List[str]] = {}
            for eq in on_ast.find_all(sqlglot_exp.EQ):
                for side in (eq.left, eq.right):
                    if isinstance(side, sqlglot_exp.Column):
                        res = self._resolve_ast_col_to_table(side, alias_map)
                        if res is not None:
                            t_n, c_n = res
                            lst = per_tbl.setdefault(t_n, [])
                            if c_n.lower() not in {x.lower() for x in lst}:
                                lst.append(c_n)
            for t_n, j_cols in per_tbl.items():
                _record(t_n, j_cols, f"join_on_key ({j.join_type})")

        # 2. Group-by lookup columns for MIN/MAX/BIT_AND/BIT_OR delete recomputation and Tier 2 group-scoped refresh.
        # SQLite SUM/TOTAL/AVG (any column can hold REAL values) and
        # VAR/STDDEV are recomputed per affected group from the base table
        # whenever a group holds a non-INTEGER value (always for join, UNION
        # ALL and DISTINCT forms); without a group-key index each such write
        # scans the whole base table.
        sqlite_native_group_recompute = self.dialect == Dialect.SQLITE and any(
            it.is_aggregate
            and it.agg_func in (
                AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG,
                AggFunc.VAR_POP, AggFunc.VAR_SAMP, AggFunc.STDDEV_POP, AggFunc.STDDEV_SAMP,
            )
            for it in self.view.select_items
        )
        # PostgreSQL/MySQL/MariaDB order-sensitive aggregates (approximate
        # SUM/AVG, VAR/STDDEV, natively recomputed AVG) recompute every
        # affected group on every write; on MySQL/MariaDB that is a locking
        # read, which without a group-key index share-locks the whole table.
        pgmy_native_group_recompute = (
            raw_plan.strategy == MaintenanceStrategy.ALGEBRAIC_DELTA
            and self._pgmy_native_recompute_items_for_plan()
        )
        # A collation-sensitive text key refreshes its displayed spelling from the
        # base rows of the group when the row supplying it leaves.
        spelling_group_scan = (
            raw_plan.strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and self._key_spelling_refresh_needed()
        )
        needs_base_group_scan = (
            raw_plan.strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA
            or spelling_group_scan
            or sqlite_native_group_recompute
            or pgmy_native_group_recompute
            or any(
                it.is_aggregate
                and it.agg_func in (AggFunc.MIN, AggFunc.MAX, AggFunc.BIT_AND, AggFunc.BIT_OR)
                for it in self.view.select_items
            )
        )
        if needs_base_group_scan and self.view.group_by_cols and self.view.base_table:
            by_tbl: Dict[str, List[str]] = {}
            for g in self.view.group_by_cols:
                try:
                    g_ast = parse_sql_ast(g, dialect=self.dialect)
                except sqlglot.errors.SqlglotError:
                    continue
                if isinstance(g_ast, sqlglot_exp.Column):
                    res = self._resolve_ast_col_to_table(g_ast, alias_map)
                    if res is not None:
                        t_n, c_n = res
                        lst = by_tbl.setdefault(t_n, [])
                        if c_n.lower() not in {x.lower() for x in lst}:
                            lst.append(c_n)
            if raw_plan.strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA:
                reason = "tier2_group_scoped_recompute"
            elif sqlite_native_group_recompute:
                reason = "sqlite_native_sum_avg_group_recompute"
            elif pgmy_native_group_recompute:
                reason = "native_order_sensitive_group_recompute"
            elif spelling_group_scan:
                reason = "group_key_spelling_refresh"
            else:
                reason = "holistic_minmax_delete_recompute"
            minmax_needs = self._minmax_group_arg_index_needs(raw_plan, by_tbl, alias_map)
            for t_n, cols in minmax_needs:
                _record(t_n, cols, "minmax_extreme_recompute")
            for t_n, g_cols in by_tbl.items():
                if any(t_n == m_t for m_t, _ in minmax_needs):
                    # (group..., arg) also serves every group-key lookup.
                    continue
                _record(t_n, g_cols, reason)

        # 3. Window PARTITION BY columns (future Tier 2 window partition scoping / partitioning reads).
        if self.view.has_window_func:
            part_cols: List[str] = []
            part_tbl = self.view.base_table
            for it in self.view.select_items:
                try:
                    ast_it = parse_sql_ast(it.raw_expr, dialect=self.dialect)
                except sqlglot.errors.SqlglotError:
                    continue
                for win in ast_it.find_all(sqlglot_exp.Window):
                    for part_e in (win.args.get("partition_by") or ()):
                        if isinstance(part_e, sqlglot_exp.Column):
                            res = self._resolve_ast_col_to_table(part_e, alias_map)
                            if res is not None and res[0].lower() == part_tbl.lower():
                                if res[1].lower() not in {x.lower() for x in part_cols}:
                                    part_cols.append(res[1])
            if part_cols and part_tbl:
                _record(part_tbl, part_cols, "window_partition_by")

        # 4. Incremental backfill PK / watermark cursor column.
        if (
            self.incremental_backfill
            and raw_plan.incremental_backfill_spec is not None
            and raw_plan.incremental_backfill_spec.pk_column
            and raw_plan.incremental_backfill_spec.pk_column.lower() != "rowid"
            and self.view.base_table
        ):
            _record(
                self.view.base_table,
                [raw_plan.incremental_backfill_spec.pk_column],
                "incremental_backfill_cursor",
            )

        return needs

    def _minmax_group_arg_index_needs(
        self,
        raw_plan: MaterializedViewPlan,
        group_cols_by_table: Dict[str, List[str]],
        alias_map: Dict[str, str],
    ) -> List[Tuple[str, List[str]]]:
        """`(table, group columns + argument)` indexes for single-table MIN/MAX.

        Deleting or updating a group's current extreme recomputes
        ``MIN/MAX(arg) ... WHERE <group key> = ...`` from the base table. An
        index on the group columns followed by the argument turns that into
        one index probe; an index on the group columns alone still reads the
        whole group (lane measurement, 40k rows, 100 extreme deletes in one
        transaction, net of the bare DELETE, (g) vs (g, v): SQLite 1967 -> 3
        us, PostgreSQL 18 1072 -> 519, MySQL 8.4 17060 -> ~0, MariaDB 11.8
        7765 -> 311). Only plain-column arguments and plain-column group keys
        of the single base table qualify, and only argument types whose index
        is safe to create and to keep writing to (``_minmax_index_arg_blocker``);
        other shapes keep the group-key index.
        """
        v = self.view
        if (
            raw_plan.strategy != MaintenanceStrategy.ALGEBRAIC_DELTA
            or self._alg_mode != "single"
            or len(v.joins) != 1
            or len(group_cols_by_table) != 1
        ):
            return []
        (t_n, g_cols), = group_cols_by_table.items()
        if len(g_cols) != len(v.group_by_cols):
            return []
        out: List[Tuple[str, List[str]]] = []
        for it in self._working_select_items:
            if not it.is_aggregate or it.agg_func not in (AggFunc.MIN, AggFunc.MAX) or not it.arg_expr:
                continue
            try:
                a_ast = parse_sql_ast(it.arg_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                continue
            if not isinstance(a_ast, sqlglot_exp.Column):
                continue
            res = self._resolve_ast_col_to_table(a_ast, alias_map)
            if res is None or res[0] != t_n:
                continue
            if self._minmax_index_arg_blocker(t_n, g_cols, res[1]) is not None:
                continue
            cols = list(g_cols) + ([res[1]] if res[1].lower() not in {c.lower() for c in g_cols} else [])
            if cols not in [c for _, c in out]:
                out.append((t_n, cols))
        return out

    def _minmax_index_arg_blocker(self, table: str, group_cols: Sequence[str], arg_col: str) -> Optional[str]:
        """Why no ``(group..., arg)`` index is recommended for this argument,
        or None when it is safe to create and to keep writing to."""
        ts = self._schemas_lower.get(table.lower())
        if ts is None:
            return "the column types are unknown"
        defs = {k.lower(): v for k, v in ts.columns.items()}
        arg_def = defs.get(arg_col.lower())
        if arg_def is None:
            return "the column type is unknown"
        return _minmax_index_type_blocker(
            self.dialect,
            arg_def.data_type,
            [defs[g.lower()].data_type if g.lower() in defs else "" for g in group_cols],
        )

    def _analyze_base_table_indexes(
        self,
        raw_plan: MaterializedViewPlan,
    ) -> Tuple[List[str], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
        """Evaluate base-table index coverage and propose missing `recommended_base_indexes`."""
        rec_ddls: List[str] = []
        rec_meta: List[Dict[str, Any]] = []
        used_existing: List[Dict[str, Any]] = []
        p = self.object_prefix if self.object_prefix else "__matview_"

        existing_inventory: Dict[str, List[Dict[str, Any]]] = {}
        for t_name in self.view.referenced_tables:
            ts = self._schemas_lower.get(t_name.lower())
            if ts is None:
                continue
            entries: List[Dict[str, Any]] = []
            eff_pk = ts.effective_pk_columns()
            if eff_pk:
                entries.append({"name": "PRIMARY KEY", "columns": list(eff_pk), "unique": True})
            for ix in ts.indexes:
                entries.append({"name": ix.name, "columns": list(ix.columns), "unique": ix.unique})
            if entries:
                existing_inventory[ts.name] = entries

        seen_rec_names: Set[str] = set()
        for tbl_name, cols, reason in self._collect_base_table_index_needs(raw_plan):
            ts = self._schemas_lower.get(tbl_name.lower())
            if ts is None:
                continue
            matched = ts.covering_indexes_for(cols)
            if matched:
                used_existing.append(
                    {
                        "table": ts.name,
                        "columns": list(cols),
                        "indexes": list(matched),
                        "reason": reason,
                    }
                )
                continue

            # MySQL rejects unprefixed indexes on TEXT/BLOB columns.
            if self.dialect == Dialect.MYSQL:
                has_unindexable = any(
                    (cd := ts.columns.get(c)) is not None
                    and any(tk in cd.data_type.upper() for tk in ("TEXT", "BLOB"))
                    for c in cols
                )
                if has_unindexable:
                    continue

            col_tag = "_".join(_sanitize_ident(c) for c in cols)
            idx_name = self._bounded_ident(
                f"{p}base_idx_",
                f"{_sanitize_ident(ts.name)}__{col_tag}",
                "",
            )
            if idx_name in seen_rec_names:
                continue
            seen_rec_names.add(idx_name)
            ddl = build_create_index_sql(
                idx_name,
                ts.name,
                [self._q(c) for c in cols],
                dialect=self.dialect,
                allow_qualified=False,
            )
            rec_ddls.append(ddl)
            rec_meta.append(
                {
                    "index_name": idx_name,
                    "table": ts.name,
                    "columns": list(cols),
                    "reason": reason,
                    "ddl": ddl,
                }
            )
        return rec_ddls, rec_meta, used_existing, existing_inventory

    def _build_compilation_diagnostics(
        self,
        raw_plan: MaterializedViewPlan,
        *,
        recommended_base_indexes: Sequence[str] = (),
        base_index_recommendations: Sequence[Dict[str, Any]] = (),
        existing_base_indexes_used: Sequence[Dict[str, Any]] = (),
        existing_base_indexes: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> PlanDiagnostics:
        tier = (
            1 if raw_plan.strategy == MaintenanceStrategy.ALGEBRAIC_DELTA
            else 2 if raw_plan.strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA
            else 3
        )
        if tier == 1:
            sel_reason, fb_reason = self._diagnose_tier1_selection()
            alg_mode = self._alg_mode
        elif tier == 2:
            sel_reason, fb_reason = self._diagnose_tier2_fallback()
            alg_mode = self._alg_mode if self._alg_mode == "window_partition" else None
        else:
            sel_reason, fb_reason = self._diagnose_tier3_fallback()
            alg_mode = None

        return PlanDiagnostics(
            strategy=raw_plan.strategy.value,
            tier=tier,
            is_incremental=(tier in (1, 2)),
            selection_reason=sel_reason,
            fallback_reason=fb_reason,
            algebraic_mode=alg_mode,
            engine_limitations=[
                {
                    "code": lim.code,
                    "description": lim.description,
                    "severity": lim.severity.value,
                }
                for lim in raw_plan.limitations
            ],
            backing_table=raw_plan.backing_table_name,
            auxiliary_tables=list(raw_plan.auxiliary_table_names),
            triggers=list(raw_plan.trigger_names),
            indexes=list(raw_plan.index_names),
            reader_view=raw_plan.view_name,
            details={
                "dialect": self.dialect.value,
                "engine_version": self.engine_version.label if self.engine_version else None,
                "base_tables": list(self.view.referenced_tables),
                "existing_base_indexes": dict(existing_base_indexes or {}),
                "existing_base_indexes_used": list(existing_base_indexes_used),
                "recommended_base_indexes": list(recommended_base_indexes),
                "base_index_recommendations": list(base_index_recommendations),
                "performance_notes": self._performance_notes() + self._minmax_index_notes(base_index_recommendations) + self._minmax_unindexable_notes() + self._sqlite_table_shape_notes_list(),
            },
        )

    def _minmax_unindexable_notes(self) -> List[str]:
        """MIN/MAX arguments for which no (group, arg) index is recommended."""
        v = self.view
        if self._alg_mode != "single" or len(v.joins) != 1 or not v.group_by_cols:
            return []
        alias_map = self._alias_to_table_map()
        g_cols: List[str] = []
        for g in v.group_by_cols:
            try:
                g_ast = parse_sql_ast(g, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return []
            res_g = self._resolve_ast_col_to_table(g_ast, alias_map) if isinstance(g_ast, sqlglot_exp.Column) else None
            if res_g is None:
                return []
            g_cols.append(res_g[1])
        notes: List[str] = []
        for it in self._working_select_items:
            if not it.is_aggregate or it.agg_func not in (AggFunc.MIN, AggFunc.MAX) or not it.arg_expr:
                continue
            try:
                a_ast = parse_sql_ast(it.arg_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                continue
            res = self._resolve_ast_col_to_table(a_ast, alias_map) if isinstance(a_ast, sqlglot_exp.Column) else None
            if res is None:
                continue
            why = self._minmax_index_arg_blocker(res[0], g_cols, res[1])
            if why is not None:
                notes.append(
                    f"minmax_extreme_recompute: no ({', '.join(g_cols + [res[1]])}) index is recommended for "
                    f"{it.raw_expr}: {why}. Deleting or updating a group's current extreme reads every row of "
                    f"the group (O(group rows)) through the group-key index; keep the group small, or "
                    f"maintain the extreme in an indexable column of the table."
                )
        return notes

    @staticmethod
    def _minmax_index_notes(base_index_recommendations: Sequence[Dict[str, Any]]) -> List[str]:
        """What to do when a MIN/MAX extreme recompute has no (group, arg) index."""
        notes: List[str] = []
        for rec in base_index_recommendations:
            if rec.get("reason") != "minmax_extreme_recompute":
                continue
            cols = ", ".join(rec.get("columns") or ())
            notes.append(
                f"minmax_extreme_recompute: deleting or updating the current MIN/MAX of a group "
                f"recomputes it from {rec.get('table')}; without an index on ({cols}) that reads "
                f"every row of the group (O(group rows)), with it it is one index probe "
                f"(O(log n)). Create it with: {rec.get('ddl')}"
            )
        return notes

    def _pgmy_native_recompute_items_for_plan(self) -> bool:
        try:
            return bool(self._pgmy_native_recompute_items())
        except Exception:
            return False

    _STRICT_REBUILD_HINT = (
        "SQLite cannot ALTER a table into STRICT: create the table with `CREATE TABLE <name> (...) STRICT` "
        "(`WITHOUT ROWID, STRICT` for a WITHOUT ROWID table), copy the rows with INSERT ... SELECT, drop "
        "the old table, rename the new one (follow the 12-step rebuild procedure of "
        "sqlite.org/lang_altertable.html, with PRAGMA foreign_keys=OFF so cascades do not delete child "
        "rows; the rebuild drops the maintenance triggers), then re-register the view. "
        "STRICT needs SQLite 3.37 or newer."
    )

    _DIAGNOSTIC_STRATEGY = {
        MaintenanceStrategy.ALGEBRAIC_DELTA: Strategy.ALGEBRAIC_DELTA,
        MaintenanceStrategy.GROUP_SCOPED_DELTA: Strategy.GROUP_SCOPED_RECOMPUTE,
        MaintenanceStrategy.ATOMIC_QUERY_SYNC: Strategy.FULL_REFRESH,
    }

    def _sqlite_strict_notes(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """NOTE (never a warning) when a non-STRICT SQLite source table costs this view something.

        A plain SQLite column only has a type *affinity*: any storage class can be stored
        in it, so matview must assume the worst. The note names the table and the columns
        that matter for this view and what STRICT would change. It is a recommendation:
        exactness never depends on it."""
        if self.dialect != Dialect.SQLITE:
            return ()
        ps = self.primary_schema
        if ps is None or not ps.columns or ps.strict:
            return ()
        plain: Dict[str, Any] = {ps.name: ps}
        # (a) The hidden non-integer counter (`__mv_acnt_*`, `__mv_fold_dirty`) exists only for a
        #     single-table algebraic-delta view, and only an aggregate over a BARE integer-affinity column
        #     can have its group recomputed because of a REAL/TEXT value that STRICT would have rejected
        #     (an expression such as q * p or CASE ... can be non-integer whatever the table declares).
        #     Items are the decomposed ones: COALESCE(SUM(q), 0) maintains an elementary SUM(q); DISTINCT
        #     aggregates always recompute their group and never use the counter.
        agg_cols: Dict[str, Set[str]] = {t: set() for t in plain}
        if strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and self._alg_mode == "single" and self._sqlite_exact_sum_enabled():
            for item in self._working_select_items:
                if not (item.is_aggregate and not item.is_distinct and item.agg_func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG) and item.arg_expr):
                    continue
                try:
                    node = parse_sql_ast(item.arg_expr, dialect=self.dialect)
                except Exception:
                    continue
                while isinstance(node, sqlglot_exp.Paren):
                    node = node.this
                if not isinstance(node, sqlglot_exp.Column):
                    continue
                for c in ps.columns:
                    if c.lower() == node.name.lower() and _sqlite_type_affinity(ps.columns[c].data_type) == "INTEGER":
                        agg_cols[ps.name].add(c)
        # (b) no trusted integer watermark column although the single primary key is an integer column
        #     (only a plain WITHOUT ROWID table can be in this state), and an incremental backfill is requested.
        watermark_table = None
        pk_defs = [c for c in ps.columns.values() if c.primary_key]
        if (
            (self.incremental_backfill or self.watermark_catalog_table is not None)  # a backfill will run
            and len(pk_defs) == 1
            and pk_defs[0].not_null
            and self._is_strict_integer_type(pk_defs[0].data_type)
            and self._resolve_pk_range_column() is None
        ):
            watermark_table = ps.name
        out: List[Diagnostic] = []
        for t, ts in plain.items():
            cols = tuple(sorted(agg_cols[t]))
            reasons: List[str] = []
            if cols:
                typed = ", ".join(f"{c} {ts.columns[c].data_type}" for c in cols)
                reasons.append(
                    f"SUM/TOTAL/AVG over {typed}: these integer-affinity columns can also hold REAL or TEXT "
                    f"values, so every group keeps a hidden non-integer counter and is recomputed from the "
                    f"base table whenever such a value is stored; a STRICT INTEGER column can never hold one, "
                    f"so those recomputes cannot happen (declare the columns INTEGER or INT)"
                )
            if t == watermark_table:
                reasons.append(
                    "incremental backfill: the integer primary key of this WITHOUT ROWID table is not a trusted "
                    "64-bit integer (it may hold REAL or TEXT), so no watermark column is available and the "
                    "backfill uses the slower group_key_batch mode (a STRICT NOT NULL integer key is trusted)"
                )
            if not reasons:
                continue
            out.append(
                Diagnostic(
                    code=SQLITE_STRICT_RECOMMENDED,
                    severity=DiagnosticSeverity.NOTE,
                    view=self.logical_view_name,
                    strategy=self._DIAGNOSTIC_STRATEGY[strategy],
                    columns=cols,
                    expressions=(),
                    message=(
                        f"{NOTE_LEAD} make source table {t} STRICT. Why: " + "; ".join(reasons) + ". "
                        f"Cost without it: group recomputes (O(group rows)) when a non-integer value is stored, "
                        f"never a wrong result. To change it: {self._STRICT_REBUILD_HINT}"
                    ),
                    details={"table": t, "columns": list(cols), "reasons": reasons},
                )
            )
        return tuple(out)

    _SQLITE_REGISTRATION_CALLS = {
        "scalar": "create_function(name, narg, func, deterministic=True)",
        "aggregate": "create_aggregate(name, narg, aggregate_class)",
        "window": "create_window_function(name, num_params, aggregate_class)",
    }

    def _sqlite_application_function_notes(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """The note that every connection writing the source tables must define the functions the view calls
        that SQLite does not have built in (``raw_view.application_functions``): the maintenance triggers run
        them inside the writer's statement. The remedy names the registration call of each kind present
        (``PRAGMA function_list`` tells scalar, aggregate and window apart, but not an application function
        from one a loaded extension provides, so the extension remedy is always given)."""
        functions = self.raw_view.application_functions
        if self.dialect != Dialect.SQLITE or not functions:
            return ()
        names = sorted({name for name, _ in functions})
        kinds = sorted({kind for _, kind in functions}, key=list(self._SQLITE_REGISTRATION_CALLS).index)
        tables = ", ".join(sorted(self.raw_view.referenced_tables))
        registration = "; ".join(
            f"{self._SQLITE_REGISTRATION_CALLS[kind]} for the {kind} function"
            f"{'s' if sum(k == kind for _, k in functions) > 1 else ''} "
            f"{', '.join(name for name, k in functions if k == kind)}"
            for kind in kinds
        )
        return (
            Diagnostic(
                code=SQLITE_APPLICATION_FUNCTION,
                severity=DiagnosticSeverity.NOTE,
                view=self.logical_view_name,
                strategy=self._DIAGNOSTIC_STRATEGY[strategy],
                columns=(),
                expressions=tuple(names),
                message=(
                    f"{NOTE_LEAD} define {', '.join(names)} on every connection that writes {tables}, with the "
                    f"definition of the connection that registered the view. Why: the maintenance triggers call the "
                    f"function inside the writer's own statement, so a connection without it fails every write with "
                    f"'no such function', and one with another definition stores other values than the live view "
                    f"returns. To change it: select a column of the base table that the writer fills in, or register "
                    f"the function on every connection before it writes (sqlite3: {registration}), or, for a function "
                    f"that a loaded extension provides, load that extension on every writer connection."
                ),
                details={
                    "functions": names,
                    "kinds": {name: sorted(k for n, k in functions if n == name) for name in names},
                    "tables": sorted(self.raw_view.referenced_tables),
                },
            ),
        )

    def _sqlite_compound_affinity_notes(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """The note for a compound ``SELECT`` column whose arms compare by different affinities (columns of different
        affinities, or a column next to a literal or an expression). SQLite answers a filter on it by the plan: pushed into
        the arms it compares by the affinity of each arm (a literal or an expression has none), not pushed it compares by
        the one of the column (none, or the first arm's). The view's own result is one of the two, and the materialized
        view stores the column under the affinity of the column, which is the second: any result the live view's plan
        admits is what the materialized view returns (the plan-admissible guarantee)."""
        if self.dialect != Dialect.SQLITE:
            return ()
        columns = self._sqlite_disagreeing_columns()
        if not columns:
            return ()
        names = ", ".join(columns)
        return (
            Diagnostic(
                code=SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT,
                severity=DiagnosticSeverity.NOTE,
                view=self.logical_view_name,
                strategy=self._DIAGNOSTIC_STRATEGY[strategy],
                columns=tuple(columns),
                expressions=(),
                message=(
                    f"{NOTE_LEAD} CAST the arms of the compound SELECT to one type in column(s) {names}. Why: its arms "
                    f"compare by different affinities (columns of different affinities, or a column next to a literal "
                    f"or an expression, which has none), so SQLite answers a filter on the column by the plan (a "
                    f"filter pushed into the arms compares by each arm's affinity, one that is not by the column's); "
                    f"the materialized view stores the column under the column's affinity, which is the result of the "
                    f"second plan: plan-admissible, not always the one the live view's plan returns. "
                    f"To change it: CAST the arms to one type (the column then has that affinity and every plan "
                    f"agrees)."
                ),
                details={"columns": list(columns)},
            ),
        )

    def _mysql_generated_index_key_diagnostics(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """Warn when a MySQL source table has an index on a generated column
        whose expression matches a grouped integer key narrowed to INT.

        MySQL's own live wire type for such a grouped query depends on the
        optimizer's access path (INT without the generated-column index,
        BIGINT when that index serves the GROUP BY); values are identical,
        only the wire type code differs."""
        if (
            self.dialect != Dialect.MYSQL
            or self.subdialect == EngineSubdialect.MARIADB
            or not (self.view.group_by_cols or self.view.has_top_level_distinct)
        ):
            return ()
        sql_dialect = _sqlglot_dialect(self.dialect)

        def _canon_expr(
            raw_sql: str,
            owner_table: str,
            owner_aliases: Set[str],
            *,
            qualify_unqualified: bool,
        ) -> Optional[str]:
            try:
                node = parse_sql_ast(raw_sql, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return None
            while isinstance(node, sqlglot_exp.Paren) and node.this is not None:
                node = node.this
            owner_low = owner_table.lower()

            def _norm_col(n: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
                if isinstance(n, sqlglot_exp.Column):
                    tbl = (n.table or "").lower()
                    if tbl in owner_aliases or (not tbl and qualify_unqualified):
                        return sqlglot_exp.Column(
                            this=sqlglot_exp.Identifier(this=n.name.lower(), quoted=False),
                            table=sqlglot_exp.Identifier(this=owner_low, quoted=False),
                        )
                    return sqlglot_exp.Column(
                        this=sqlglot_exp.Identifier(this=n.name.lower(), quoted=False),
                        table=sqlglot_exp.Identifier(this=tbl, quoted=False) if tbl else None,
                    )
                return n

            try:
                out = node.transform(_norm_col)
                # Unwrap redundant parens around leaves/nested parens only,
                # preserving operator-precedence parens like `(s + s) % 3`.
                changed = True
                while changed:
                    changed = False

                    def _unwrap_safe(n: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
                        nonlocal changed
                        if isinstance(n, sqlglot_exp.Paren) and isinstance(
                            n.this, (sqlglot_exp.Column, sqlglot_exp.Literal, sqlglot_exp.Null, sqlglot_exp.Paren)
                        ):
                            changed = True
                            return n.this
                        return n

                    out = out.transform(_unwrap_safe)
                    while isinstance(out, sqlglot_exp.Paren) and out.this is not None:
                        out = out.this
                rendered = out.sql(dialect=sql_dialect)
                # Lowercase SQL keywords/identifiers while preserving string-literal case.
                toks = _tokenize_sql(rendered, read=sql_dialect)
                if not toks:
                    return rendered.lower()
                parts: List[str] = []
                pos = 0
                for tk in toks:
                    if tk.start > pos:
                        parts.append(rendered[pos:tk.start].lower())
                    seg = rendered[tk.start : tk.end + 1]
                    parts.append(seg if tk.token_type == SQLGlotTokenType.STRING else seg.lower())
                    pos = tk.end + 1
                if pos < len(rendered):
                    parts.append(rendered[pos:].lower())
                return "".join(parts)
            except Exception:
                return None

        # Collect indexed generated columns across all referenced source tables.
        indexed_gen: List[Tuple[str, str, str, str, Set[str]]] = []
        source_refs: List[Tuple[str, Set[str]]] = []
        seen_tables: Set[str] = set()
        for j in self.view.joins:
            t_low = j.table_name.lower()
            aliases = {t_low}
            if j.alias:
                aliases.add(j.alias.lower())
            if t_low not in seen_tables:
                seen_tables.add(t_low)
                source_refs.append((j.table_name, aliases))
            else:
                for idx_i, (tn, al) in enumerate(source_refs):
                    if tn.lower() == t_low:
                        source_refs[idx_i] = (tn, al | aliases)
        if not source_refs and self.view.base_table:
            source_refs.append((self.view.base_table, {self.view.base_table.lower()}))

        single_source = len(source_refs) == 1
        for t_name, aliases in source_refs:
            ts = self._schemas_lower.get(t_name.lower())
            if ts is None:
                continue
            cols_low = {k.lower(): cd for k, cd in ts.columns.items()}
            index_entries: List[Tuple[str, Tuple[str, ...]]] = [
                (ix.name, ix.columns) for ix in ts.indexes
            ]
            if ts.pk_columns:
                index_entries.append(("PRIMARY", ts.pk_columns))
            for ix_name, ix_cols in index_entries:
                for col_name in ix_cols:
                    cd = cols_low.get(col_name.lower())
                    if cd is None or not cd.generated or not cd.generation_expr:
                        continue
                    canon_gen = _canon_expr(
                        cd.generation_expr, ts.name, aliases, qualify_unqualified=True
                    )
                    if canon_gen:
                        indexed_gen.append((ts.name, cd.name, ix_name, canon_gen, aliases))

        if not indexed_gen:
            return ()

        out: List[Diagnostic] = []
        seen_matches: Set[Tuple[str, str, str, str]] = set()
        for item in self.view.select_items:
            if item.is_aggregate:
                continue
            narrow = self._mysql_group_key_narrow_integer_type(item.raw_expr)
            if narrow not in ("INT", "INT UNSIGNED"):
                continue
            for t_name, gen_col, ix_name, canon_gen, aliases in indexed_gen:
                canon_key = _canon_expr(
                    item.raw_expr,
                    t_name,
                    aliases,
                    qualify_unqualified=single_source,
                )
                if canon_key != canon_gen:
                    continue
                match_id = (item.alias, t_name, gen_col, ix_name)
                if match_id in seen_matches:
                    continue
                seen_matches.add(match_id)
                out.append(
                    Diagnostic(
                        code=MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT,
                        severity=DiagnosticSeverity.INFO,
                        view=self.logical_view_name,
                        strategy=self._DIAGNOSTIC_STRATEGY[strategy],
                        columns=(item.alias,),
                        expressions=(item.raw_expr.strip(),),
                        message=(
                            f"grouped integer key {item.raw_expr.strip()!r} (column {item.alias!r}) matches "
                            f"indexed generated column {t_name}.{gen_col} (index {ix_name}). "
                            f"MySQL reports INT for this live GROUP BY without that index and BIGINT when "
                            f"the optimizer serves the GROUP BY through {ix_name}; values are identical, "
                            f"only the wire type code is plan-dependent, and the materialized view stores {narrow}."
                        ),
                        details={
                            "table": t_name,
                            "generated_column": gen_col,
                            "index": ix_name,
                            "stored_type": narrow,
                        },
                    )
                )
        return tuple(out)

    def _fallback_diagnostics(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """Announced fallbacks of this plan (see matview.diagnostics)."""
        routed = (
            self._exact_routing_diagnostics(strategy)
            + self._collation_fallback_diagnostics(strategy)
            + self._sqlite_fk_cascade_join_diagnostics(strategy)
        )
        if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC and not routed and not self._order_sensitive_float_items():
            # Every full refresh is announced; a routing or collation fallback
            # already names its specific reason (and is not repeated here), and
            # so does the floating-point strategy diagnostic
            # (FLOAT_RELAXED_REFRESH / FLOAT_RELAXED_MAINTENANCE, see
            # _float_strategy_diagnostics) of a view with order-sensitive
            # float aggregates.
            return (self._full_refresh_diagnostic(strategy),)
        having = self.view.having_clause
        if not having or strategy != MaintenanceStrategy.GROUP_SCOPED_DELTA or not _has_subquery_aggregate(having, self.dialect):
            # (The HAVING-subquery note describes the group-scoped recompute;
            # a full-refresh plan is announced by the routing diagnostic.)
            return routed
        cost = (
            "a write to a table the subquery reads recomputes every group of the view; other writes "
            "recompute the touched groups."
        )
        if self.dialect == Dialect.MYSQL:
            cost = cost[:-1] + (
                "; concurrent writers to the subquery's table deadlock (error 1213) and roll back "
                "(about 45% of writes with 4 concurrent writers, measured on MySQL 8.4 and MariaDB 10.11)."
            )
        return routed + (
            Diagnostic(
                code=HAVING_SUBQUERY_AGGREGATE_FALLBACK,
                severity=DiagnosticSeverity.INFO,
                view=self.logical_view_name,
                strategy=Strategy.GROUP_SCOPED_RECOMPUTE,
                columns=(),
                expressions=(having.strip(),),
                message=exact_fallback_message(
                    Strategy.GROUP_SCOPED_RECOMPUTE,
                    "HAVING compares with an aggregate inside a scalar subquery, which the algebraic "
                    "decomposition cannot maintain.",
                    cost,
                    "move the scalar-subquery condition out of HAVING (e.g. filter when reading the view).",
                ),
                details={"maintenance_strategy": strategy.value},
            ),
        )

    def _collation_fallback_diagnostics(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """The full-refresh fallback taken because a group/DISTINCT/set-operation key
        has a collation matview cannot reproduce in its key text (see
        ``_key_collation_fallback_reason``)."""
        if strategy != MaintenanceStrategy.ATOMIC_QUERY_SYNC or self._exact_full_refresh_fallback() is not None:
            return ()
        nat_strategy, nat_mode = self._natural_strategy_and_mode()
        reason = self._key_collation_fallback_reason(nat_strategy, nat_mode)
        if not reason:
            return ()
        if self.dialect == Dialect.POSTGRES and "cannot derive its nondeterministic collation" in reason:
            how_to_change = (
                "give the key expression an explicit COLLATE naming its (nondeterministic) collation, e.g. "
                "(x).s COLLATE ci, so the stored copy can carry it, or group by the column itself."
            )
        elif self.dialect == Dialect.POSTGRES and nat_mode in ("distinct", "setop"):
            how_to_change = (
                "run PostgreSQL 15+ (UNIQUE NULLS NOT DISTINCT keeps nondeterministic-collation keys "
                'incremental), or give the key an explicit deterministic COLLATE (e.g. COLLATE "C").'
            )
        elif self.dialect == Dialect.POSTGRES:
            how_to_change = (
                "run PostgreSQL 15+ (UNIQUE NULLS NOT DISTINCT keeps nondeterministic-collation keys "
                "incremental), declare the key columns NOT NULL, or give the key an explicit deterministic "
                'COLLATE (e.g. COLLATE "C").'
            )
        elif self.dialect == Dialect.MYSQL and "binary string column" in reason:
            how_to_change = (
                "group by HEX(<column>) (one text value per byte string, so the key stays incremental), or "
                "keep the binary column out of the GROUP BY / DISTINCT."
            )
        else:
            how_to_change = (
                "use a single-table GROUP BY over a plain base-table column (or an expression with an "
                "explicit COLLATE) whose collation is supported (SQLite BINARY/NOCASE/RTRIM; MySQL/MariaDB "
                "any single-level collation), keep DISTINCT/set-operation/join/DISTINCT-aggregate keys "
                "on byte-exact collations (SQLite BINARY; MySQL/MariaDB NO PAD binary), keep MySQL "
                "set-operation columns off FLOAT/DOUBLE (an exact numeric type has one representation per "
                "value), or fold the value explicitly."
            )
        return (
            Diagnostic(
                code=COLLATION_KEY_FALLBACK,
                severity=DiagnosticSeverity.INFO,
                view=self.logical_view_name,
                strategy=Strategy.FULL_REFRESH,
                columns=(),
                expressions=(reason,),
                message=exact_fallback_message(
                    Strategy.FULL_REFRESH,
                    f"incremental maintenance cannot keep this key exact under the engine's key equality: {reason}.",
                    "every write to a table the view reads recomputes the whole view from the original query "
                    "(cost proportional to the size of the view query, on every engine).",
                    how_to_change,
                ),
                details={"maintenance_strategy": strategy.value, "natural_strategy": nat_strategy.value, "natural_mode": nat_mode},
            ),
        )

    def _sqlite_fk_cascade_join_diagnostics(self, strategy: MaintenanceStrategy) -> Tuple[Diagnostic, ...]:
        """The exact fallback taken on SQLite when cascading FK actions couple
        two join occurrences of an otherwise incremental view: a Tier 1 join
        rebuilds only in its cascade parents' AFTER UPDATE/DELETE triggers,
        any other coupled shape refreshes fully on every write."""
        if self._exact_full_refresh_fallback() is not None:
            return ()
        remedy = (
            "replace the cascading ON UPDATE/DELETE actions between the joined tables with NO ACTION/RESTRICT "
            "and update or delete the child rows explicitly, so that every write is maintained incrementally"
        )
        if strategy == MaintenanceStrategy.ALGEBRAIC_DELTA:
            parents = self._sqlite_fk_cascade_rebuild_tables()
            reason = self._sqlite_fk_cascade_join_reason(self.strategy, self._alg_mode)
            if not parents or not reason:
                return ()
            evs_low = self._sqlite_fk_cascade_rebuild_events()
            rebuild_events = {t: list(evs_low.get(t.lower(), ())) for t in parents}
            per_table = "; ".join(f"{' and '.join(rebuild_events[t])} on {t}" for t in parents)
            names = ", ".join(parents)
            reason = (
                f"{reason}. Only {per_table} rebuild the view, in the AFTER triggers of those cascade parent "
                "table(s), which SQLite runs after the cascaded rows and their triggers."
            )
            skip_notes: List[str] = []
            for t in parents:
                if "UPDATE" not in rebuild_events[t]:
                    continue
                t_ts = self._schemas_lower.get(t.lower())
                ref_cols = self._referenced_columns_for_table(t)
                if t_ts is not None and {c.lower() for c in ref_cols} >= {c.lower() for c in t_ts.columns}:
                    skip_notes.append(
                        f"an UPDATE of {t} rebuilds unless it leaves every column of {t} unchanged, since the "
                        "query reads all of them (e.g. through * or COUNT(*))"
                    )
                else:
                    skip_notes.append(
                        f"an UPDATE of {t} leaving the columns the view reads from it ({', '.join(ref_cols)}) "
                        "unchanged is skipped"
                    )
            skip_s = f" ({'; '.join(skip_notes)})" if skip_notes else ""
            cost = (
                f"O(size of the query result and its inputs) per rebuilding updated or deleted row of {names}"
                f"{skip_s}; every other write (every INSERT, and the other UPDATE/DELETE writes) stays an "
                "O(1)-per-row algebraic join delta."
            )
            nat_strategy, nat_mode = strategy, self._alg_mode
            remedy += " (O(1)-per-row algebraic join deltas)."
            diag_strategy = Strategy.CASCADE_PARENT_REBUILD
        elif strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
            nat_strategy, nat_mode = self._natural_strategy_and_mode()
            if self._key_collation_fallback_reason(nat_strategy, nat_mode):
                return ()
            reason = self._sqlite_fk_cascade_join_reason(nat_strategy, nat_mode)
            if not reason or self._sqlite_fk_cascade_rebuild_supported(nat_strategy, nat_mode):
                return ()
            reason = f"{reason}."
            cost = (
                "every write to a joined table re-runs the view query and replaces the stored result "
                "(O(size of the query result and its inputs) per affected row on SQLite)."
            )
            parents = ()
            remedy += "."
            rebuild_events = {
                j.table_name: ["INSERT", "UPDATE", "DELETE"]
                for j in self.view.joins
            }
            diag_strategy = Strategy.FULL_REFRESH
        else:
            return ()
        return (
            Diagnostic(
                code=SQLITE_FK_CASCADE_JOIN_FULL_REFRESH,
                severity=DiagnosticSeverity.INFO,
                view=self.logical_view_name,
                strategy=diag_strategy,
                columns=(),
                expressions=(reason,),
                message=exact_fallback_message(diag_strategy, reason, cost, remedy),
                details={
                    "maintenance_strategy": strategy.value,
                    "natural_strategy": nat_strategy.value,
                    "natural_mode": nat_mode,
                    "rebuild_tables": list(parents),
                    # {source table: events whose AFTER trigger rebuilds the view}
                    "rebuild_events": rebuild_events,
                },
            ),
        )

    def _sqlite_table_shape_notes_list(self) -> List[str]:
        """Which matview-owned SQLite tables keep their rowid / are not STRICT, and why."""
        if self.dialect != Dialect.SQLITE:
            return []
        return [f"sqlite_table_shape: {n}" for n in self._sqlite_table_shape_notes.values()]

    def _full_refresh_reasons(self) -> List[str]:
        """Why no incremental strategy applies: the query shapes that the
        algebraic and group-scoped strategies cannot maintain."""
        v = self.view
        reasons: List[str] = []
        if v.has_cte:
            reasons.append("it uses a CTE that cannot be inlined into a single maintainable query")
        if v.has_subquery_in_from:
            reasons.append("it reads from a derived table (subquery in FROM)")
        if v.has_compound_set_op:
            reasons.append("it combines queries with UNION/INTERSECT/EXCEPT in a shape no strategy maintains")
        if v.has_window_func:
            reasons.append("it uses window functions without a common PARTITION BY")
        if v.has_distinct_on:
            reasons.append("it uses PostgreSQL DISTINCT ON")
        if v.has_limit_or_order:
            reasons.append("it has ORDER BY/LIMIT")
        scalar_exprs = [it.raw_expr for it in v.select_items] + ([v.where_clause] if v.where_clause else [])
        def _has_subquery_safely(e: str) -> bool:
            try:
                return _has_subquery_ast(e, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                return False  # a diagnostic must never fail the compilation

        if any(_has_subquery_safely(e) for e in scalar_exprs):
            reasons.append("it contains a (correlated) scalar subquery in the SELECT list or WHERE clause")
        has_agg = any(it.is_aggregate for it in v.select_items)
        if has_agg and not v.group_by_cols:
            reasons.append(
                "it is a global aggregate (no GROUP BY) whose aggregates cannot be folded algebraically "
                "(e.g. DISTINCT VAR/STDDEV/BIT_XOR on SQLite)"
            )
        if not reasons:
            reasons.append("no algebraic or group-scoped strategy applies to this query shape")
        return reasons

    def _full_refresh_diagnostic(self, strategy: MaintenanceStrategy) -> Diagnostic:
        return Diagnostic(
            code=FULL_REFRESH_FALLBACK,
            severity=DiagnosticSeverity.INFO,
            view=self.logical_view_name,
            strategy=Strategy.FULL_REFRESH,
            columns=(),
            expressions=(),
            message=exact_fallback_message(
                Strategy.FULL_REFRESH,
                (lambda r: r[0].upper() + r[1:] + ".")("; ".join(self._full_refresh_reasons())),
                "every write to a table the view reads re-runs the original query and replaces the "
                "stored result (O(size of the query result and its inputs) per statement on PostgreSQL, "
                "and per affected row on SQLite and MySQL/MariaDB, whose triggers are row-level).",
                "rewrite the view as a single-level GROUP BY (or projection) over base tables without "
                "CTEs, derived tables, correlated subqueries or global DISTINCT statistical/bitwise "
                "aggregates, so that a cheaper strategy applies.",
            ),
            details={"maintenance_strategy": strategy.value, "reasons": self._full_refresh_reasons()},
        )

    def _performance_notes(self) -> List[str]:
        """Documented maintenance cost classes that are not O(1) per write."""
        notes: List[str] = []
        if self.dialect in (Dialect.POSTGRES, Dialect.MYSQL) and self._alg_mode in ("single", "union_all_agg"):
            if self._pgmy_native_recompute_items_for_plan():
                notes.append(
                    "native_order_sensitive_group_recompute: approximate SUM/AVG, VAR/STDDEV and "
                    "natively recomputed AVG columns are recomputed from the base table for every "
                    "affected group on every write, in a separate statement after the group row is "
                    "locked (O(group rows) with a group-key index, O(table) without)."
                )
                if self.dialect == Dialect.MYSQL:
                    notes.append(
                        "mysql_locking_group_recompute: on MySQL/MariaDB that recompute is a locking "
                        "read (LOCK IN SHARE MODE). Without an index on the group-key columns InnoDB "
                        "share-locks every scanned base row until commit, so concurrent writers to "
                        "different groups deadlock frequently (InnoDB rolls one back with error 1213; "
                        "retry it). Create the indexes in recommended_base_indexes."
                    )
            return notes
        if self.dialect != Dialect.SQLITE:
            return notes
        exact_sum_items = [
            it for it in self.view.select_items
            if it.is_aggregate and it.agg_func in (AggFunc.SUM, AggFunc.TOTAL, AggFunc.AVG)
        ]
        if not exact_sum_items:
            return notes
        if self.view.joins and len(self.view.joins) > 1 or any(it.is_distinct for it in exact_sum_items) \
                or self._alg_mode in ("union_all_agg", "join"):
            notes.append(
                "sqlite_sum_total_avg_native_recompute_always: join, UNION ALL and DISTINCT "
                "SUM/TOTAL/AVG recompute each affected group from the base table(s) on every "
                "write (O(group rows) with a group/join-key index, O(table) without)."
            )
        else:
            notes.append(
                "sqlite_sum_total_avg_native_recompute_on_real: a group holding any non-INTEGER "
                "value (any value of a REAL-affinity column) is recomputed from the base table on "
                "every write (O(group rows) with a group-key index, O(table) without); "
                "integer-only groups keep the O(1) exact fold."
            )
        return notes

    def _pg_plan_prologue(self, raw_plan: MaterializedViewPlan) -> Tuple[List[str], List[str]]:
        """PostgreSQL objects every plan statement may depend on, run first in
        the trigger DDLs (after the structure, before population): the
        collation guard, and the canonical-key-text function when any
        statement of this compile (including the incremental-backfill
        queries) calls it. Returns ``(trigger_ddls, function_names)``."""
        trigger_ddls = list(raw_plan.trigger_ddls)
        function_names = list(raw_plan.function_names)
        if self.dialect != Dialect.POSTGRES:
            return trigger_ddls, function_names
        prologue: List[str] = []
        fn = self._pg_key_text_fn()
        # Every statement that calls the function is built by
        # `_canonical_group_pk_expr` (dialects/base.py), which records the use
        # in the compile-wide `compile_usage`; no generated SQL is searched.
        uses_key_text_fn = self.compile_usage.pg_key_text_fn
        guard = self._pg_collation_guard_ddl(
            uses_key_text_fn=uses_key_text_fn,
            is_full_refresh=(raw_plan.strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC),
        )
        if guard:
            prologue.append(guard)
        if uses_key_text_fn:
            prologue.append(self._pg_key_text_fn_ddl())
            function_names.append(f"{fn}(anyelement)")
        return prologue + trigger_ddls, function_names

    def _finalize_plan_backfill(self, raw_plan: MaterializedViewPlan) -> MaterializedViewPlan:
        if self.dialect == Dialect.SQLITE:
            # The writer guards of the source tables insert into this probe
            # table; it and its trigger belong to the view like any other
            # auxiliary object (created, rebuilt-empty and dropped with it).
            probe_t, probe_ddl, probe_trg, probe_trg_ddl = self._sqlite_writer_probe_statements()
            raw_plan = replace(
                raw_plan,
                auxiliary_table_names=[*raw_plan.auxiliary_table_names, probe_t],
                auxiliary_table_ddls=[*raw_plan.auxiliary_table_ddls, probe_ddl],
                trigger_ddls=[*raw_plan.trigger_ddls, probe_trg_ddl],
                trigger_names=[*raw_plan.trigger_names, probe_trg],
            )
        full_sqls = list(raw_plan.initial_populate_sqls)
        inc_sqls = self._build_dialect_incremental_populate_sqls(raw_plan)
        # After every statement is built: the prologue reads what they recorded in compile_usage.
        pg_trigger_ddls, pg_function_names = self._pg_plan_prologue(raw_plan)
        active_sqls = inc_sqls if self.incremental_backfill else full_sqls
        rec_ddls, rec_meta, used_existing, existing_inv = self._analyze_base_table_indexes(raw_plan)
        diagnostics = self._build_compilation_diagnostics(
            raw_plan,
            recommended_base_indexes=rec_ddls,
            base_index_recommendations=rec_meta,
            existing_base_indexes_used=used_existing,
            existing_base_indexes=existing_inv,
        )
        strategy_diagnostics = list(self._fallback_diagnostics(raw_plan.strategy))
        strategy_diagnostics.extend(self._mysql_generated_index_key_diagnostics(raw_plan.strategy))
        strict_notes = (
            *self._sqlite_strict_notes(raw_plan.strategy),
            *self._sqlite_application_function_notes(raw_plan.strategy),
            *self._sqlite_compound_affinity_notes(raw_plan.strategy),
        )
        strategy_diagnostics.extend(strict_notes)
        if strict_notes and diagnostics is not None:
            # Plan diagnostics are immutable; create a new value with the
            # additional CLI recommendation rather than mutating its details.
            diagnostics = replace(
                diagnostics,
                details={
                    **diagnostics.details,
                    "recommendations": [d.to_dict() for d in strict_notes],
                },
            )
        emit_diagnostics(strategy_diagnostics)
        return MaterializedViewPlan(
            dialect=raw_plan.dialect,
            strategy=raw_plan.strategy,
            view_spec=raw_plan.view_spec,
            backing_table_name=raw_plan.backing_table_name,
            backing_table_ddl=raw_plan.backing_table_ddl,
            auxiliary_table_ddls=raw_plan.auxiliary_table_ddls,
            index_ddls=raw_plan.index_ddls,
            initial_populate_sqls=active_sqls,
            trigger_ddls=pg_trigger_ddls,
            readonly_trigger_ddls=raw_plan.readonly_trigger_ddls,
            user_columns=raw_plan.user_columns,
            reader_view_ddl=raw_plan.reader_view_ddl,
            incremental_backfill_spec=raw_plan.incremental_backfill_spec,
            auxiliary_table_names=raw_plan.auxiliary_table_names,
            trigger_names=raw_plan.trigger_names,
            function_names=pg_function_names,
            limitations=raw_plan.limitations,
            object_prefix=raw_plan.object_prefix,
            db_view_name=raw_plan.db_view_name,
            index_names=raw_plan.index_names,
            user_indexes=raw_plan.user_indexes,
            sub_plans=raw_plan.sub_plans,
            incremental_backfill=self.incremental_backfill,
            batch_size=self.batch_size,
            full_populate_sqls=full_sqls,
            incremental_populate_sqls=inc_sqls,
            engine_version=self.engine_version,
            utc_maintenance=self._mysql_utc_maintenance(),
            session_pins=tuple((pin.name, int(pin.value)) for pin in self._mysql_trigger_session_pins()),
            diagnostics=diagnostics,
            trigger_temporary_tables=raw_plan.trigger_temporary_tables,
            recommended_base_indexes=rec_ddls,
            base_index_recommendations=rec_meta,
            strategy_diagnostics=strategy_diagnostics,
        )

    def _refuse_trigger_record_aliases(self) -> None:
        """Refuse a table, join, subquery or CTE alias, or a base table, named OLD or NEW
        (any case, any quoting). The maintenance statements run inside triggers, where
        OLD/NEW name the changed row: qualified references such as ``OLD.x`` (or ``"old".x``
        for a table of that name) would silently read the trigger record instead of the
        scanned table."""
        for tbl in tuple(self.view.referenced_tables) + (self.view.base_table,):
            if _strip_outer_ident_quotes(str(tbl)).lower() in ("old", "new"):
                raise UnsupportedMaterializedViewError(
                    f"The base table {tbl!r} is not supported: OLD and NEW are the trigger records of the "
                    "maintenance statements, so a table with that name (in any case or quoting) would be "
                    "confused with the changed row. Rename the table or read it through a view."
                )
        try:
            ast = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return
        if not isinstance(ast, sqlglot_exp.Expr):
            return
        for ta in ast.find_all(sqlglot_exp.TableAlias):
            name = ta.this.name if ta.this is not None and getattr(ta.this, "name", None) else ""
            if _strip_outer_ident_quotes(str(name)).lower() in ("old", "new"):
                raise UnsupportedMaterializedViewError(
                    f"The alias {name!r} is not supported: OLD and NEW are the trigger records of the "
                    "maintenance statements, so a table, join, subquery or CTE alias with that name "
                    "(in any case or quoting) would resolve to the changed row. Rename the alias."
                )

    def _compile_single_plan(self) -> MaterializedViewPlan:
        emitted_from = len(self.compile_usage.trigger_tables)
        self._refuse_trigger_record_aliases()
        if self.dialect == Dialect.POSTGRES and self.raw_view.raw_select_sql:
            # `SELECT *` / `rel.*` over a CTE or derived table that is itself a set operation: the
            # output columns would be expanded from the base tables, not from the set operation.
            try:
                star_ast = parse_sql_ast(self.raw_view.raw_select_sql.strip(), dialect=self.dialect)
            except Exception:
                star_ast = None
            relation_nodes: List[Any] = []
            if isinstance(star_ast, sqlglot_exp.Select):
                for arg_key in ("from_", "from", "joins", "with_", "with"):
                    arg_val = star_ast.args.get(arg_key)
                    relation_nodes.extend(arg_val if isinstance(arg_val, list) else [arg_val])
            if isinstance(star_ast, sqlglot_exp.Select) and any(
                n is not None and n.find(sqlglot_exp.SetOperation) is not None for n in relation_nodes
            ):
                if any(
                    isinstance(proj, sqlglot_exp.Star)
                    or (isinstance(proj, sqlglot_exp.Column) and isinstance(proj.this, sqlglot_exp.Star))
                    for proj in star_ast.expressions
                ):
                    raise UnsupportedMaterializedViewError(
                        "SELECT * (or rel.*) over a CTE or derived table that is itself a set operation is not "
                        "supported (the output columns would be taken from the base tables, not from the set "
                        "operation); list the columns explicitly."
                    )
        if self.dialect == Dialect.POSTGRES:
            self._enforce_pg_no_pseudotype_outputs()
        if self.strategy == MaintenanceStrategy.ALGEBRAIC_DELTA:
            if self._alg_mode == "join":
                raw = self._compile_tier1_join_algebraic()
            elif self._alg_mode == "setop":
                raw = self._compile_tier1_zset_setop()
            elif self._alg_mode == "distinct":
                raw = self._compile_tier1_zset_distinct()
            elif self._alg_mode == "projection":
                raw = self._compile_tier1_zset_projection()
            elif self._alg_mode == "union_all_agg":
                raw = self._compile_tier1_union_all_agg()
            else:
                raw = self._compile_tier1_algebraic()
        elif self.strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA:
            raw = self._compile_tier2_group_scoped()
        else:
            raw = self._compile_tier3_atomic_sync()
        if self.dialect == Dialect.MYSQL:
            self._enforce_mariadb_statistical_exactness(raw.reader_view_ddl or "")
            self._enforce_mariadb_aggregate_left_sides()
            self._enforce_quantified_comparisons()
            self._enforce_mysql_minmax_typing()
        plan = self._finalize_plan_backfill(raw)
        diags = list(getattr(getattr(self, "_context", None), "strategy_diagnostics", ()) or ())
        if diags:
            plan = replace(plan, strategy_diagnostics=[*plan.strategy_diagnostics, *diags])
        # The tables the triggers went on, as their DDL names them: checked
        # against the engine's dependencies (manager._dependency_mismatches).
        plan = replace(
            plan,
            trigger_sources=tuple(
                dict.fromkeys(self._q_source(t) for t in self.compile_usage.trigger_tables[emitted_from:])
            ),
        )
        return self._bind_source_relations(plan)

    def _bind_source_relations(self, plan: MaterializedViewPlan) -> MaterializedViewPlan:
        """Keep the writer's session from deciding which tables the maintenance
        triggers use (see `name_binding`). PostgreSQL code already reads the
        sources schema-qualified (bound when the compilation context was built);
        MySQL/MariaDB triggers check that no ``TEMPORARY`` table hides a table
        the view reads or a matview table."""
        if self.dialect != Dialect.MYSQL or self._mariadb_cannot_see_temporary_tables():
            return plan
        guarded = guard_mysql_temporary_tables(
            plan.trigger_ddls,
            self._maintained_relations(plan),
            mariadb=self.subdialect == EngineSubdialect.MARIADB,
        )
        return replace(plan, trigger_ddls=guarded)

    def _maintained_relations(self, plan: MaterializedViewPlan) -> List[str]:
        """The stored tables the plan's code reads or writes: the base tables the
        view reads (the engine's dependencies; offline, matview's own reading,
        known tables only: a name that is no table cannot be hidden) and the
        matview's own tables."""
        read: List[str] = [name for _, name, _ in self.view.engine_tables]
        by_lower = {ts.name.lower(): ts.name for ts in self.schemas.values()}
        for sql in () if read else (self.raw_view.raw_select_sql, self.view.raw_select_sql):
            if sql:  # offline: the tables matview's own reading finds
                read += [by_lower[n.lower()] for n in view_relations(sql, self.dialect) if n.lower() in by_lower]
        own = [
            plan.backing_table_name,
            *plan.auxiliary_table_names,
            self.watermark_catalog_table,
            self.repair_fence_catalog_table,
        ]
        return [*read, *(str(r).strip("`") for r in own if r)]

    def _mariadb_cannot_see_temporary_tables(self) -> bool:
        return (
            self.subdialect == EngineSubdialect.MARIADB
            and not self.engine_version.supports_mariadb_temporary_table_listing
        )

    def compile(self) -> MaterializedViewPlan:
        first_plan = self._compile_single_plan()
        if not self.raw_view.additional_views:
            return first_plan

        sub_plans: List[MaterializedViewPlan] = [first_plan]
        for extra_v in self.raw_view.additional_views:
            sub_comp = self.__class__(
                schemas=self.schemas,
                view_spec=extra_v,
                dialect=self.dialect,
                ignore_limitations=self.ignore_limitations,
                accept_limitations=self.accepted_limitations,
                silence_diagnostics=getattr(getattr(self, "_context", None), "silence_diagnostics", ()),
                object_prefix=self.object_prefix,
                incremental_backfill=self.incremental_backfill,
                batch_size=self.batch_size,
                strict=self.strict,
                engine_version=self.engine_version,
                watermark_catalog_table=self.watermark_catalog_table,
                pg_fillfactor=getattr(self, "pg_fillfactor", 80),
                sqlite_strict_backing=self.sqlite_strict_backing,
                sqlite_without_rowid=self.sqlite_without_rowid,
                repair_fence_catalog_table=self.repair_fence_catalog_table,
            )
            sub_plans.append(sub_comp._compile_single_plan())

        return MaterializedViewPlan(
            dialect=first_plan.dialect,
            strategy=first_plan.strategy,
            view_spec=first_plan.view_spec,
            backing_table_name=first_plan.backing_table_name,
            backing_table_ddl=first_plan.backing_table_ddl,
            auxiliary_table_ddls=[d for sp in sub_plans for d in sp.auxiliary_table_ddls],
            index_ddls=[d for sp in sub_plans for d in sp.index_ddls],
            initial_populate_sqls=[d for sp in sub_plans for d in sp.initial_populate_sqls],
            trigger_ddls=[d for sp in sub_plans for d in sp.trigger_ddls],
            readonly_trigger_ddls=[d for sp in sub_plans for d in sp.readonly_trigger_ddls],
            user_columns=first_plan.user_columns,
            reader_view_ddl=first_plan.reader_view_ddl,
            incremental_backfill_spec=first_plan.incremental_backfill_spec,
            auxiliary_table_names=[n for sp in sub_plans for n in sp.auxiliary_table_names],
            trigger_names=[n for sp in sub_plans for n in sp.trigger_names],
            function_names=[n for sp in sub_plans for n in sp.function_names],
            limitations=[lim for sp in sub_plans for lim in sp.limitations],
            object_prefix=first_plan.object_prefix,
            db_view_name=first_plan.db_view_name,
            index_names=[n for sp in sub_plans for n in sp.index_names],
            user_indexes=first_plan.user_indexes,
            sub_plans=sub_plans,
            utc_maintenance=all(sp.utc_maintenance for sp in sub_plans),
            session_pins=union_session_pins(sub_plans),
            incremental_backfill=self.incremental_backfill,
            batch_size=self.batch_size,
            full_populate_sqls=[d for sp in sub_plans for d in sp.full_populate_sqls],
            incremental_populate_sqls=[d for sp in sub_plans for d in sp.incremental_populate_sqls],
            engine_version=self.engine_version,
            diagnostics=first_plan.diagnostics,
            strategy_diagnostics=[d for sp in sub_plans for d in sp.strategy_diagnostics],
            trigger_temporary_tables=[t for sp in sub_plans for t in sp.trigger_temporary_tables],
        )


def _is_bare_word_token(tok: Any) -> bool:
    return tok.token_type != SQLGlotTokenType.IDENTIFIER and _is_word_or_ident_token(tok)


def _star_qualifier(select_expr: str, dialect: Dialect) -> Optional[str]:
    """For a select-list star: ``""`` for ``*``, the lower-cased relation name
    for ``t.*`` (and ``s.t.*``); None when `select_expr` is not a star."""
    try:
        node = parse_sql_ast(select_expr, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return None
    if isinstance(node, sqlglot_exp.Star):
        return ""
    if isinstance(node, sqlglot_exp.Column) and isinstance(node.this, sqlglot_exp.Star):
        return node.table.lower()
    return None


def _group_by_position(expr: str, dialect: Dialect, subdialect: EngineSubdialect) -> Optional[int]:
    """The 1-based select-list position a GROUP BY term names (an unsigned integer literal; on MariaDB also
    ``TRUE``, which it reads as position 1 where MySQL reads a constant), else None."""
    try:
        toks = _tokenize_sql(expr, read=_sqlglot_dialect(dialect), commands=False)
    except sqlglot.errors.SqlglotError:
        return None
    if len(toks) != 1:
        return None
    if toks[0].token_type == SQLGlotTokenType.TRUE and subdialect == EngineSubdialect.MARIADB:
        return 1
    lexeme = toks[0].text
    if toks[0].token_type != SQLGlotTokenType.NUMBER or not (lexeme.isascii() and lexeme.isdigit()):
        return None
    return int(lexeme)


def _strip_key_ordering_and_collation(key_spec: str, dialect: Dialect) -> str:
    """An index key spec without its ``ASC``/``DESC``, ``NULLS FIRST|LAST`` and
    ``COLLATE <name>`` words: the rest of its source text, stripped."""
    try:
        toks = _tokenize_sql(key_spec, read=_sqlglot_dialect(dialect), commands=False)
    except sqlglot.errors.SqlglotError:
        return key_spec.strip()
    n = len(toks)

    def _word(k: int) -> str:
        return toks[k].text.upper() if k < n and _is_bare_word_token(toks[k]) else ""

    removed: List[Tuple[int, int]] = []  # half-open source spans
    idx = 0
    while idx < n:
        w = _word(idx)
        if w in ("ASC", "DESC"):
            removed.append((toks[idx].start, toks[idx].end + 1))
            idx += 1
        elif w == "NULLS" and _word(idx + 1) in ("FIRST", "LAST"):
            removed.append((toks[idx].start, toks[idx + 1].end + 1))
            idx += 2
        elif w == "COLLATE" and idx + 1 < n:
            # The collation name: adjacent name, quoted-name, literal and dot tokens.
            start = toks[idx].start
            idx += 1
            prev_end = toks[idx].end
            idx += 1
            while idx < n and toks[idx].start == prev_end + 1 and toks[idx].token_type in (
                SQLGlotTokenType.DOT, SQLGlotTokenType.IDENTIFIER, SQLGlotTokenType.VAR, SQLGlotTokenType.STRING,
            ):
                prev_end = toks[idx].end
                idx += 1
            removed.append((start, prev_end + 1))
        else:
            idx += 1
    pieces: List[str] = []
    cursor = 0
    for start, end in removed:
        pieces.append(key_spec[cursor:start])
        cursor = end
    pieces.append(key_spec[cursor:])
    return "".join(pieces).strip()


_PG_FIXED_KEY_BYTES = {
    **dict.fromkeys(("SMALLINT", "INT2", "SMALLSERIAL", "BOOL", "BOOLEAN"), 2),
    **dict.fromkeys(
        (
            "INTEGER", "INT", "INT4", "BIGINT", "INT8", "SERIAL", "BIGSERIAL", "SERIAL4", "SERIAL8",
            "REAL", "FLOAT4", "DOUBLE PRECISION", "FLOAT8", "FLOAT", "DATE", "TIME", "TIMETZ",
            "TIMESTAMP", "TIMESTAMPTZ", "MONEY", "MACADDR", "OID",
            "TIME WITH TIME ZONE", "TIME WITHOUT TIME ZONE",
            "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE",
        ),
        8,
    ),
    **dict.fromkeys(("INTERVAL", "UUID", "MACADDR8"), 16),
    **dict.fromkeys(("INET", "CIDR"), 24),
}
# Fixed-size types that take one precision modifier, and the trailing words they allow after it.
_PG_PRECISION_TYPES = {
    "FLOAT": ((),),
    "INTERVAL": ((),),
    "TIME": ((), ("WITH", "TIME", "ZONE"), ("WITHOUT", "TIME", "ZONE")),
    "TIMESTAMP": ((), ("WITH", "TIME", "ZONE"), ("WITHOUT", "TIME", "ZONE")),
}
_PG_KEY_LIMIT_BYTES = 2600  # 2704-byte btree tuple limit minus header/alignment margin


def _pg_key_bytes(data_type: str) -> Optional[int]:
    """Upper bound of a PostgreSQL btree key column in bytes, or None when the
    type's values are unbounded or long (TEXT, BYTEA, JSONB, arrays, ...).
    Character types count 4 bytes per character (UTF-8) plus the varlena
    header; NUMERIC(p) counts its digit groups."""
    tt = parse_type_text(data_type, Dialect.POSTGRES)
    if tt is None or not tt.plain_head or tt.array_dims or tt.collation is not None:
        return None
    name = tt.name
    if tt.params is None:
        return None if tt.modifiers else _PG_FIXED_KEY_BYTES.get(name)
    if name in _PG_PRECISION_TYPES:
        if tt.modifiers in _PG_PRECISION_TYPES[name] and len(tt.params) == 1 and tt.param_int(0) is not None:
            return _PG_FIXED_KEY_BYTES[name]
        return None
    if tt.modifiers:
        return None
    if name in ("NUMERIC", "DECIMAL") and len(tt.params) in (1, 2):
        p = tt.param_int(0)
        if p is not None and p <= 300 and (len(tt.params) == 1 or tt.param_int(1, signed=True) is not None):
            return (p + 3) // 4 * 2 + 8
        return None
    if name in ("CHARACTER VARYING", "VARCHAR", "CHARACTER", "CHAR", "BPCHAR") and len(tt.params) == 1:
        n = tt.param_int(0)
        if n is not None and n <= 100:
            return n * 4 + 4
    return None


_MYSQL_INT_BYTES = {"TINYINT": 1, "SMALLINT": 2, "MEDIUMINT": 3, "INT": 4, "INTEGER": 4, "BIGINT": 8}
_MYSQL_KEY_LIMIT_BYTES = 3072  # InnoDB DYNAMIC/COMPRESSED row formats
_MYSQL_SIGN_WORDS = frozenset({"UNSIGNED", "SIGNED", "ZEROFILL"})
# TEXT/BLOB columns have no index without a prefix length (error 1170), so an
# auto-index candidate over one is left out.
_MYSQL_UNINDEXABLE_LOB_TYPES = frozenset({
    "TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT", "TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB",
})
_MYSQL_COLLATED_TYPES = frozenset({
    "CHAR", "VARCHAR", "CHARACTER", "NCHAR", "NVARCHAR", "TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT",
    "ENUM", "SET", "JSON",
})
_MYSQL_PREFIX_ONLY_TYPES = frozenset({"TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB", "GEOMETRY", "POINT"})
_MYSQL_ZERO_WIDTH_TYPE_WORDS = frozenset({("CHAR",), ("VARCHAR",), ("BINARY",), ("VARBINARY",)})


def _mysql_key_bytes(data_type: str) -> Optional[int]:
    """Upper bound of a column's InnoDB key part in bytes (utf8mb4 assumed for
    character columns: 4 bytes per character), or None when not modelled."""
    tt = parse_type_text(data_type, Dialect.MYSQL)
    if tt is None or not tt.plain_head or tt.array_dims or tt.collation is not None:
        return None
    if any(w not in _MYSQL_SIGN_WORDS for w in tt.modifiers):
        return None
    if tt.params is not None and (len(tt.params) > 2 or not tt.params_are_ints):
        return None
    words = [w for k, w in enumerate(tt.head_words) if k == 0 or w not in _MYSQL_SIGN_WORDS]
    name = " ".join(words)
    n = tt.param_int(0)
    if name in _MYSQL_INT_BYTES:
        return _MYSQL_INT_BYTES[name]
    if name in ("DECIMAL", "NUMERIC", "DEC", "FIXED"):
        return ((n or 10) + 1) // 2 + 1
    if name in ("FLOAT", "DOUBLE", "DOUBLE PRECISION", "REAL"):
        return 8
    if name in ("DATE", "YEAR", "TIME", "DATETIME", "TIMESTAMP", "BOOL", "BOOLEAN", "BIT"):
        return 8
    if name in ("CHAR", "VARCHAR", "CHARACTER", "CHARACTER VARYING", "NCHAR", "NVARCHAR"):
        return (n if n is not None else 1) * 4 + 2
    if name in ("BINARY", "VARBINARY"):
        return (n if n is not None else 1) + 2
    return None


def _minmax_index_type_blocker(dialect: Dialect, arg_type: str, group_types: Sequence[str]) -> Optional[str]:
    """Why a ``(group..., arg)`` btree is not recommended for these types.

    * PostgreSQL: a btree row is limited to 2704 bytes; an index on a column
      whose values can be longer (TEXT, unbounded or long VARCHAR, BYTEA,
      JSONB, unconstrained NUMERIC, arrays, ...) makes later writes of long
      values fail. Only fixed-size types, NUMERIC(p <= 300) and
      CHAR/VARCHAR(n <= 100) qualify.
    * MySQL/MariaDB: character arguments compare under their collation
      (case- and, for PAD SPACE collations, trailing-space-insensitive by
      default), so an index changes which of several equal-comparing values
      the live query returns; and every key must fit InnoDB's 3072 bytes.
      Numeric, temporal and BINARY/VARBINARY arguments qualify within that
      limit.
    * SQLite: no row-size limit; every type qualifies.
    """
    if dialect == Dialect.SQLITE:
        return None
    if dialect == Dialect.POSTGRES:
        if _pg_key_bytes(arg_type) is None:
            return (
                f"values of type {arg_type} can exceed PostgreSQL's 2704-byte btree row limit, so writing a "
                f"long value after creating the index would fail"
            )
        total = 0
        for ty in [arg_type, *group_types]:
            b = _pg_key_bytes(ty)
            if b is None:
                return (
                    f"group key values of type {ty or 'unknown'} can make the index row exceed PostgreSQL's "
                    f"2704-byte btree limit"
                )
            total += b
        if total > _PG_KEY_LIMIT_BYTES:
            return (
                f"an index row would take up to {total} bytes, more than PostgreSQL's btree limit "
                f"(2704 bytes including the row header)"
            )
        return None
    head_word = type_head_word(arg_type, Dialect.MYSQL)
    if head_word in _MYSQL_COLLATED_TYPES:
        return (
            f"{arg_type} values compare under the column's collation (case- and trailing-space-insensitive "
            f"by default), so an index would change which of several equal values the live query returns"
        )
    if head_word in _MYSQL_PREFIX_ONLY_TYPES:
        return f"{arg_type} columns cannot be indexed without a prefix length"
    total = 0
    for ty in [arg_type, *group_types]:
        b = _mysql_key_bytes(ty)
        if b is None:
            return f"the key length of type {ty or 'unknown'} is not modelled"
        total += b
    if total > _MYSQL_KEY_LIMIT_BYTES:
        return f"the key would take up to {total} bytes, more than InnoDB's {_MYSQL_KEY_LIMIT_BYTES}-byte limit"
    return None
