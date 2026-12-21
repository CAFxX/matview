"""Engine-independent immutable schemas, plans, diffs, and typed CompilationContext/LogicalIR."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import sqlglot
from sqlglot import TokenType as SQLGlotTokenType

from .bound_sql import BoundSQL
from .diagnostics import Diagnostic, DiagnosticSeverity
from ._immutable import deep_freeze as _deep_freeze, deep_thaw as _deep_thaw
from .engines import (
    AggFunc,
    DEFAULT_OBJECT_PREFIX,
    Dialect,
    EngineSubdialect,
    EngineVersion,
    MaintenanceStrategy,
    TransparencyLimitation,
)


# MySQL/MariaDB session settings that decide what an expression of the maintained view computes (the scale of
# ``/`` and ``AVG``, the length at which ``GROUP_CONCAT`` cuts) although the trigger runs in the writer's session:
# each maps to the type of the trigger variable that saves the writer's value. The maintenance triggers run
# with the registering session's value, which the stored column types were derived under.
MYSQL_PINNED_SESSION_SETTINGS: Mapping[str, str] = {
    "div_precision_increment": "INT",
    "group_concat_max_len": "BIGINT UNSIGNED",
}


def union_session_pins(plans: Sequence[Any]) -> Tuple[Tuple[str, int], ...]:
    """The session settings the maintenance of any of ``plans`` runs under (one registration: equal values)."""
    return tuple(sorted({pin for plan in plans for pin in plan.session_pins}))


@dataclass(frozen=True)
class SessionPin:
    """A session variable a MySQL/MariaDB maintenance trigger sets for its statements (and restores)."""

    name: str
    value: str  # a SQL literal
    decl_type: str  # type of the trigger variable that saves the writer's value


@dataclass(frozen=True)
class ColumnDef:
    name: str
    data_type: str
    not_null: bool = False
    primary_key: bool = False
    # A generated (computed) column changes without being named in an
    # UPDATE's SET list. Set by DDL parsing and PostgreSQL catalog introspection.
    generated: bool = False
    # PostgreSQL 18+ VIRTUAL generated column: cannot be read directly from
    # statement-trigger transition tables, so triggers compute it from
    # ``generation_expr`` over the non-virtual transition columns.
    generated_virtual: bool = False
    generation_expr: Optional[str] = None
    # True only for a SQLite single-column INTEGER PRIMARY KEY (without DESC or
    # WITHOUT ROWID), which is SQLite's guaranteed 64-bit signed-integer rowid alias.
    is_rowid_alias: bool = False
    # The column's declared collation (SQLite ``COLLATE NOCASE``, MySQL/MariaDB
    # ``COLLATE utf8mb4_0900_ai_ci``, ...), upper-cased; None when none is declared
    # (the engine's default applies: BINARY on SQLite).
    collation: Optional[str] = None
    # PostgreSQL 12+: True when the column (or any domain/array/range/multirange/
    # composite field inside its type) uses a nondeterministic collation.
    nondeterministic_collation: bool = False
    # MySQL 8.0.23+/MariaDB: an ``INVISIBLE`` column is left out of ``SELECT *`` (it is still
    # readable by name), so a ``*`` expands to the visible columns only.
    invisible: bool = False

    @property
    def effective_collation(self) -> Optional[str]:
        """The declared collation: the explicit field, else the ``COLLATE x``
        carried inside ``data_type`` (live MySQL/MariaDB/PostgreSQL introspection)."""
        if self.collation:
            return self.collation
        dt = self.data_type or ""
        if not dt:
            return None
        try:
            toks = sqlglot.Dialect.get_or_raise("sqlite").tokenize(dt)
        except Exception:
            return None
        for idx, tok in enumerate(toks):
            if tok.token_type == SQLGlotTokenType.COLLATE and idx + 1 < len(toks):
                if (
                    idx + 3 < len(toks)
                    and toks[idx + 2].token_type == SQLGlotTokenType.DOT
                ):
                    return toks[idx + 3].text.upper()
                return toks[idx + 1].text.upper()
        return None


def _strip_single_quoted_ident(s: str) -> Optional[str]:
    """If ``s`` is a single quoted SQL identifier, return its unescaped text; else None."""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        if '"' not in inner.replace('""', ""):
            return inner.replace('""', '"')
    elif len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        inner = s[1:-1]
        if "`" not in inner.replace("``", ""):
            return inner.replace("``", "`")
    elif len(s) >= 2 and s[0] == "[" and s[-1] == "]" and "]" not in s[1:-1]:
        return s[1:-1]
    return None


def _split_top_level_dots_simple(s: str) -> List[str]:
    """Split ``s`` on '.' outside quotes and parentheses."""
    parts: List[str] = []
    cur: List[str] = []
    depth = 0
    quote: Optional[str] = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote is not None:
            cur.append(ch)
            if quote == "[" and ch == "]":
                quote = None
            elif ch == quote:
                if i + 1 < n and s[i + 1] == quote:
                    cur.append(s[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ('"', "`", "["):
            quote = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")" and depth > 0:
            depth -= 1
            cur.append(ch)
        elif ch == "." and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur).strip())
    return parts


def _normalize_index_column_key(
    col_spec: str,
    known_columns_lower: Optional[frozenset[str]] = None,
) -> str:
    """Normalize a column or key specification for prefix-coverage comparison."""
    s = str(col_spec or "").strip()
    if known_columns_lower and s.lower() in known_columns_lower:
        return s.lower()
    single = _strip_single_quoted_ident(s)
    if single is not None:
        return single.strip().lower()
    try:
        toks = sqlglot.Dialect.get_or_raise("sqlite").tokenize(s)
    except Exception:
        toks = []
    if toks:
        end = len(toks)
        # Strip trailing top-level NULLS FIRST/LAST, ASC/DESC, COLLATE <name>.
        if (
            end >= 2
            and toks[end - 2].text.upper() == "NULLS"
            and toks[end - 1].text.upper() in ("FIRST", "LAST")
        ):
            end -= 2
        if end >= 1 and toks[end - 1].token_type in (SQLGlotTokenType.ASC, SQLGlotTokenType.DESC):
            end -= 1
        if end >= 2 and toks[end - 2].token_type == SQLGlotTokenType.COLLATE:
            end -= 2
        elif (
            end >= 4
            and toks[end - 4].token_type == SQLGlotTokenType.COLLATE
            and toks[end - 2].token_type == SQLGlotTokenType.DOT
        ):
            end -= 4
        if end < len(toks):
            s = s[: toks[end - 1].end + 1] if end > 0 else ""
    s = s.strip()
    if known_columns_lower and s.lower() in known_columns_lower:
        return s.lower()
    single2 = _strip_single_quoted_ident(s)
    if single2 is not None:
        return single2.strip().lower()
    if "." in s and not s.startswith("("):
        parts = _split_top_level_dots_simple(s)
        if len(parts) > 1 and parts[-1]:
            s = parts[-1]
            single3 = _strip_single_quoted_ident(s)
            if single3 is not None:
                return single3.strip().lower()
    return s.strip().lower()


@dataclass(frozen=True)
class TableIndexDef:
    name: str
    table_name: str
    columns: Tuple[str, ...]
    unique: bool = False
    where_clause: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))


@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: Mapping[str, ColumnDef]
    fk_cascade_actions: Tuple[str, ...] = ()
    fk_cascade_edges: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    has_foreign_keys: bool = False
    is_partitioned: bool = False
    has_on_conflict_replace: bool = False
    indexes: Tuple[TableIndexDef, ...] = ()
    pk_columns: Tuple[str, ...] = ()
    without_rowid: bool = False
    strict: bool = False
    #: PostgreSQL: the schema a live connection resolves the table in.
    db_schema: str = ""

    @property
    def fk_cascade_targets(self) -> Tuple[str, ...]:
        return tuple(t for t, _ in self.fk_cascade_edges if t)

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", _deep_freeze(self.columns))
        object.__setattr__(self, "indexes", tuple(self.indexes))
        object.__setattr__(self, "pk_columns", tuple(self.pk_columns))
        object.__setattr__(self, "fk_cascade_actions", tuple(self.fk_cascade_actions))
        object.__setattr__(self, "fk_cascade_edges", _deep_freeze(self.fk_cascade_edges))

    def star_columns(self) -> Tuple[ColumnDef, ...]:
        """The columns ``SELECT *`` expands to, in order: INVISIBLE ones are left out."""
        return tuple(c for c in self.columns.values() if not c.invisible)

    def effective_pk_columns(self) -> Tuple[str, ...]:
        if self.pk_columns:
            return self.pk_columns
        pks = tuple(c.name for c in self.columns.values() if c.primary_key)
        return pks if len(pks) == 1 else ()

    def covering_indexes_for(
        self,
        cols: Sequence[str],
        *,
        partial_ok: bool = False,
    ) -> Tuple[str, ...]:
        """Return existing index / PRIMARY KEY names whose leading columns cover `cols`."""
        known_cols = frozenset(c.lower() for c in self.columns)
        req = [_normalize_index_column_key(c, known_cols) for c in cols if str(c).strip()]
        if not req:
            return ()
        matches: List[str] = []
        pk_cols = [_normalize_index_column_key(c, known_cols) for c in self.effective_pk_columns()]
        if pk_cols and len(pk_cols) >= len(req) and pk_cols[: len(req)] == req:
            matches.append("PRIMARY KEY")
        for idx in self.indexes:
            if idx.where_clause and not partial_ok:
                continue
            idx_cols = [_normalize_index_column_key(c, known_cols) for c in idx.columns]
            if len(idx_cols) >= len(req) and idx_cols[: len(req)] == req:
                if idx.name not in matches:
                    matches.append(idx.name)
        return tuple(matches)

    def has_index_covering(
        self,
        cols: Sequence[str],
        *,
        partial_ok: bool = False,
    ) -> bool:
        return bool(self.covering_indexes_for(cols, partial_ok=partial_ok))


@dataclass(frozen=True)
class SelectItem:
    raw_expr: str
    alias: str
    is_aggregate: bool
    agg_func: Optional[AggFunc] = None
    arg_expr: Optional[str] = None
    extra_args: Optional[str] = None
    is_distinct: bool = False
    filter_where: Optional[str] = None
    source_col: Optional[str] = None


@dataclass(frozen=True)
class JoinSpec:
    join_type: str  # "FROM", "INNER JOIN", "LEFT JOIN", "CROSS JOIN"
    table_name: str
    alias: str
    on_condition: Optional[str] = None


@dataclass(frozen=True)
class ViewIndexSpec:
    columns: Tuple[str, ...]
    name: Optional[str] = None
    unique: bool = False
    where_clause: Optional[str] = None
    using_method: Optional[str] = None
    target_view: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))


@dataclass(frozen=True)
class ViewSpec:
    view_name: str
    raw_select_sql: str
    base_table: str
    joins: Tuple[JoinSpec, ...]
    referenced_tables: Tuple[str, ...]
    select_items: Tuple[SelectItem, ...]
    where_clause: Optional[str] = None
    group_by_cols: Tuple[str, ...] = ()
    having_clause: Optional[str] = None
    has_cte: bool = False
    has_window_func: bool = False
    has_compound_set_op: bool = False
    has_top_level_distinct: bool = False
    has_distinct_on: bool = False
    has_limit_or_order: bool = False
    has_subquery_in_from: bool = False
    user_indexes: Tuple[ViewIndexSpec, ...] = ()
    additional_views: Tuple["ViewSpec", ...] = ()
    # Original user SELECT SQL before plain-view inlining (None when no plain
    # SQL views were inlined).
    original_select_sql: Optional[str] = None
    # Sorted (plain_view_name, normalized_view_def_sql) pairs transitively
    # inlined into raw_select_sql, included in drift signatures.
    referenced_plain_views: Tuple[Tuple[str, str], ...] = ()
    # (UPPER function name, native result type or None) of user-defined
    # aggregates classified through the engine catalog (matview.native_functions).
    native_aggregates: Tuple[Tuple[str, Optional[str]], ...] = ()
    # ("UPPER_NAME/arity", native result type) of scalar functions sqlglot
    # does not model, from the same catalog lookup.
    native_scalar_types: Tuple[Tuple[str, str], ...] = ()
    # (lower-case output column, the engine's type with collation) of every
    # output column, bound on a live server (manager._with_bound_view);
    # empty offline and on SQLite.
    native_result_types: Tuple[Tuple[str, str], ...] = ()
    # (UPPER function name, why) of calls the engine could not classify as
    # aggregate or scalar (catalog unreadable / unavailable): the view is
    # maintained by full refresh. ``functions_classified`` marks a spec the
    # manager has run through the catalog lookup; offline specs are not.
    unclassified_functions: Tuple[Tuple[str, str], ...] = ()
    functions_classified: bool = False
    # SQLite: UPPER names of the functions of the connection that are SQLite's own and that no application function
    # (scalar, aggregate or window, of any arity) replaces: a call written with such a name runs the built-in, and so
    # does the operator implemented through it (LIKE, GLOB). None when the connection's catalog was not read
    # (offline generation); empty when it lists nothing. Neither trusts any call.
    sqlite_builtin_functions: Optional[Tuple[str, ...]] = None
    # UPPER names of PostgreSQL calls outside FROM that the catalog marks
    # set-returning (``proretset``) beyond the built-ins known statically
    # (matview.native_functions.set_returning_functions): the view is
    # maintained by full refresh, since such a call returns zero or more rows
    # per input row.
    catalog_set_returning: Tuple[str, ...] = ()
    # (call as written, UPPER name) of the calls the engine reports as not deterministic (SQLite: the scalar
    # function it would run lacks SQLITE_DETERMINISTIC in PRAGMA function_list; see
    # matview.native_functions.sqlite_nondeterministic_calls): the planner refuses the view
    # (NONDETERMINISTIC_EXPR), since the live view runs such a call again at every read.
    nondeterministic_calls: Tuple[Tuple[str, str], ...] = ()
    # (lower-case name, kind: scalar | aggregate | window) of the functions the view calls that SQLite does not have
    # built in (registered by the connection: application functions, loaded extensions;
    # matview.native_functions.sqlite_application_functions). The maintenance triggers call them in every
    # writer's statement.
    application_functions: Tuple[Tuple[str, str], ...] = ()
    # The engine's dependencies (matview.binding), set at registration on a
    # live connection, empty offline: (schema, name, kind) of every base
    # table a write to which can change the view, PostgreSQL partitions
    # included (kind "partition"). The maintenance triggers go on exactly
    # these tables.
    engine_tables: Tuple[Tuple[str, str, str], ...] = ()
    # Lower-case names of the base-table columns the engine reports the view
    # reads (over all its tables); None: every column (the engine does not
    # report them all, or offline).
    engine_read_columns: Optional[Tuple[str, ...]] = None
    # (schema, name) of the user functions (outside pg_catalog) the engine
    # reports the view calls, PostgreSQL only: their definitions are part of
    # the schema signature (redefining one is drift).
    engine_functions: Tuple[Tuple[str, str], ...] = ()
    # Why ``referenced_tables`` (matview's own reading of the definition)
    # are not the engine's tables, None when they are: the view is then
    # maintained by full refresh, with triggers on ``engine_tables``.
    dependency_mismatch: Optional[str] = None
    # PostgreSQL: the schemas generated functions search between pg_catalog and
    # pg_temp (matview.binding BoundView.code_search_path); empty offline, where
    # the functions record the applying session's path instead.
    code_search_path: Tuple[str, ...] = ()
    # PostgreSQL GUC-dependent text/JSON/XML output formatting refusal from
    # matview.binding, if any (raised after planner checks so stable/volatile
    # and whole-row refusals keep their established priority).
    bound_guc_output_error: Optional[str] = None
    # MySQL/MariaDB: (name, value) of the MYSQL_PINNED_SESSION_SETTINGS in the registering session, set at
    # registration on a live connection; empty offline, where nothing is known of the writer or the registrar.
    session_pins: Tuple[Tuple[str, int], ...] = ()
    # MySQL/MariaDB: the registering session's sql_mode makes a cut GROUP_CONCAT an error in an INSERT/UPDATE (the
    # triggers run under that mode), not a warning.
    strict_dml: bool = False

    def __post_init__(self) -> None:
        for name in (
            "joins", "referenced_tables", "select_items", "group_by_cols",
            "user_indexes", "additional_views", "referenced_plain_views",
            "native_aggregates", "native_scalar_types", "native_result_types",
            "unclassified_functions", "sqlite_builtin_functions", "catalog_set_returning", "nondeterministic_calls",
            "application_functions", "engine_tables",
            "engine_read_columns", "engine_functions", "code_search_path", "session_pins",
        ):
            object.__setattr__(self, name, _deep_freeze(getattr(self, name)))


@dataclass(frozen=True)
class IncrementalBackfillSpec:
    mode: str  # "pk_range_fold", "group_key_batch", "offset_batch"
    pk_column: Optional[str] = None
    # pk_range_fold: bound with (lower, upper); group_key_batch: with the keys.
    chunk_sql_templates: Sequence[BoundSQL] = ()
    # pk_range_fold: the chunk statements of the standalone backfill script.
    script_chunk_sqls: Sequence[str] = ()
    distinct_group_query: Optional[str] = None
    offset_insert_template: Optional[BoundSQL] = None  # bound with (limit, offset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "chunk_sql_templates", tuple(self.chunk_sql_templates))
        object.__setattr__(self, "script_chunk_sqls", tuple(self.script_chunk_sqls))


@dataclass(frozen=True)
class PlanDiagnostics:
    strategy: str
    tier: int
    is_incremental: bool
    selection_reason: str
    fallback_reason: Optional[str] = None
    algebraic_mode: Optional[str] = None
    engine_limitations: Sequence[Mapping[str, Any]] = ()
    backing_table: str = ""
    auxiliary_tables: Sequence[str] = ()
    triggers: Sequence[str] = ()
    indexes: Sequence[str] = ()
    reader_view: Optional[str] = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "engine_limitations", tuple(_deep_freeze(self.engine_limitations)))
        object.__setattr__(self, "auxiliary_tables", tuple(self.auxiliary_tables))
        object.__setattr__(self, "triggers", tuple(self.triggers))
        object.__setattr__(self, "indexes", tuple(self.indexes))
        object.__setattr__(self, "details", _deep_freeze(self.details))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy": self.strategy,
            "tier": self.tier,
            "is_incremental": self.is_incremental,
            "selection_reason": self.selection_reason,
            "fallback_reason": self.fallback_reason,
            "algebraic_mode": self.algebraic_mode,
            "engine_limitations": _deep_thaw(self.engine_limitations),
            "backing_table": self.backing_table,
            "auxiliary_tables": list(self.auxiliary_tables),
            "triggers": list(self.triggers),
            "indexes": list(self.indexes),
            "reader_view": self.reader_view,
            "details": _deep_thaw(self.details),
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def keys(self):
        return self.to_dict().keys()

    def values(self):
        return self.to_dict().values()

    def items(self):
        return self.to_dict().items()

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict()

    def __iter__(self):
        return iter(self.to_dict())


@dataclass(frozen=True)
class MaterializedViewPlan:
    dialect: Dialect
    strategy: MaintenanceStrategy
    view_spec: ViewSpec
    backing_table_name: str
    backing_table_ddl: str
    auxiliary_table_ddls: Sequence[str]
    index_ddls: Sequence[str]
    initial_populate_sqls: Sequence[str]
    trigger_ddls: Sequence[str]
    readonly_trigger_ddls: Sequence[str] = ()
    user_columns: Sequence[str] = ()
    reader_view_ddl: Optional[str] = None
    incremental_backfill_spec: Optional[IncrementalBackfillSpec] = None
    auxiliary_table_names: Sequence[str] = ()
    trigger_names: Sequence[str] = ()
    function_names: Sequence[str] = ()
    limitations: Sequence[TransparencyLimitation] = field(default_factory=list)
    object_prefix: str = DEFAULT_OBJECT_PREFIX
    db_view_name: str = ""
    index_names: Sequence[str] = ()
    user_indexes: Sequence[ViewIndexSpec] = ()
    sub_plans: Sequence["MaterializedViewPlan"] = ()
    incremental_backfill: bool = False
    batch_size: int = 1000
    full_populate_sqls: Sequence[str] = ()
    incremental_populate_sqls: Sequence[str] = ()
    engine_version: Optional[EngineVersion] = None
    diagnostics: Optional[PlanDiagnostics] = None
    recommended_base_indexes: Sequence[str] = ()
    base_index_recommendations: Sequence[Mapping[str, Any]] = ()
    # matview.diagnostics.Diagnostic objects: the maintenance strategy chosen
    # where the fast exact algebraic maintenance does not apply.
    strategy_diagnostics: Sequence[Diagnostic] = ()
    # The base tables the maintenance triggers go on, as the trigger DDL
    # names them (relation SQL): compared with the engine's dependencies at
    # registration (matview.binding).
    trigger_sources: Sequence[str] = ()
    # Temporary tables the maintenance triggers create at every firing (the MariaDB
    # fresh refresh): the trigger definer needs CREATE TEMPORARY TABLES, checked at
    # registration.
    trigger_temporary_tables: Sequence[str] = ()
    # MySQL/MariaDB: the backing table is filled and maintained with the session in UTC.
    utc_maintenance: bool = False
    # MySQL/MariaDB: the session settings (name, value) the maintenance triggers run under, which the statements
    # that fill the backing table (population, backfill, bulk refresh) run under as well.
    session_pins: Tuple[Tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "auxiliary_table_ddls", "index_ddls", "initial_populate_sqls",
            "trigger_ddls", "readonly_trigger_ddls", "user_columns",
            "auxiliary_table_names", "trigger_names", "function_names",
            "index_names", "user_indexes", "sub_plans", "full_populate_sqls",
            "incremental_populate_sqls", "recommended_base_indexes",
            "strategy_diagnostics", "limitations", "trigger_sources", "trigger_temporary_tables",
        ):
            object.__setattr__(self, name, _deep_freeze(getattr(self, name)))
        object.__setattr__(self, "base_index_recommendations", _deep_freeze(self.base_index_recommendations))
        if self.diagnostics is None:
            object.__setattr__(self, "diagnostics", self._build_default_diagnostics())

    def _build_default_diagnostics(self) -> PlanDiagnostics:
        tier = (
            1 if self.strategy == MaintenanceStrategy.ALGEBRAIC_DELTA
            else 2 if self.strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA
            else 3
        )
        is_inc = tier in (1, 2)
        sel_reason = f"Tier {tier} {self.strategy.value} maintenance."
        fb_reason = None
        if tier == 2:
            fb_reason = "Holistic aggregate, group structure, or dialect constraints require Tier 2 group-scoped recomputation."
        elif tier == 3:
            fb_reason = "Query complexity (e.g. window function, CTE, or subqueries) requires Tier 3 atomic refresh."
        return PlanDiagnostics(
            strategy=self.strategy.value,
            tier=tier,
            is_incremental=is_inc,
            selection_reason=sel_reason,
            fallback_reason=fb_reason,
            algebraic_mode=None,
            engine_limitations=tuple([
                {
                    "code": lim.code,
                    "description": lim.description,
                    "severity": lim.severity.value,
                }
                for lim in self.limitations
            ]),
            backing_table=self.backing_table_name,
            auxiliary_tables=list(self.auxiliary_table_names),
            triggers=list(self.trigger_names),
            indexes=list(self.index_names),
            reader_view=self.logical_view_name,
            details={
                "dialect": self.dialect.value,
                "engine_version": self.engine_version.label if self.engine_version else None,
            },
        )

    @property
    def subdialect(self) -> EngineSubdialect:
        if self.engine_version is not None:
            return self.engine_version.subdialect
        return EngineSubdialect(self.dialect.value)

    @property
    def view_name(self) -> str:
        # The SQL view name is user-facing; object_prefix is reserved for
        # catalog, backing, trigger, and auxiliary implementation objects.
        return self.logical_view_name

    @property
    def logical_view_name(self) -> str:
        raw = self.view_spec.view_name
        if self.object_prefix and raw.startswith(self.object_prefix):
            return raw[len(self.object_prefix) :]
        return raw

    @property
    def initial_populate_sql(self) -> str:
        return "\n\n".join(self.initial_populate_sqls)

    @property
    def has_watermark_triggers(self) -> bool:
        if self.sub_plans:
            return all(sp.has_watermark_triggers for sp in self.sub_plans)
        return any("backfill_active" in trig for trig in self.trigger_ddls)

    def get_populate_statements(
        self,
        incremental_backfill: Optional[bool] = None,
        batch_size: Optional[int] = None,
    ) -> List[str]:
        use_inc = self.incremental_backfill if incremental_backfill is None else incremental_backfill
        eff_batch = self.batch_size if batch_size is None else batch_size
        if use_inc and self.incremental_populate_sqls:
            if eff_batch != self.batch_size and self.batch_size > 0:
                old_b = str(self.batch_size)
                new_b = str(eff_batch)
                pg_dialect = sqlglot.Dialect.get_or_raise("postgres")

                class _NoCmdPgTokenizer(pg_dialect.tokenizer_class):
                    COMMANDS = set()

                pg_tok = _NoCmdPgTokenizer(dialect="postgres")

                def _rewrite_batch_tokens(text: str) -> str:
                    try:
                        toks = pg_tok.tokenize(text)
                    except Exception:
                        return text
                    spans: List[Tuple[int, int, str]] = []
                    n_toks = len(toks)
                    for idx, tok in enumerate(toks):
                        if tok.token_type == SQLGlotTokenType.HEREDOC_STRING:
                            raw_len = (tok.end + 1) - tok.start
                            tag_len = (raw_len - len(tok.text)) // 2
                            if tag_len >= 2 and raw_len == len(tok.text) + 2 * tag_len:
                                inner_start = tok.start + tag_len
                                inner_end = tok.end + 1 - tag_len
                                inner_rewritten = _rewrite_batch_tokens(tok.text)
                                if inner_rewritten != tok.text:
                                    spans.append((inner_start, inner_end, inner_rewritten))
                            continue
                        if tok.token_type == SQLGlotTokenType.STRING:
                            continue
                        if tok.token_type != SQLGlotTokenType.NUMBER or tok.text != old_b:
                            continue
                        # Pattern 1: __mv_batch_size BIGINT (DEFAULT | :=) <old_b>
                        if (
                            idx >= 3
                            and toks[idx - 3].text.lower() == "__mv_batch_size"
                            and toks[idx - 2].token_type == SQLGlotTokenType.BIGINT
                            and toks[idx - 1].token_type in (SQLGlotTokenType.DEFAULT, SQLGlotTokenType.COLON_EQ)
                        ):
                            spans.append((tok.start, tok.end + 1, new_b))
                            continue
                        # Pattern 2: ((ROW_NUMBER() OVER () - 1) / <old_b>) AS __mv_batch_id
                        if (
                            idx >= 12
                            and idx + 3 < n_toks
                            and toks[idx - 12].token_type == SQLGlotTokenType.L_PAREN
                            and toks[idx - 11].token_type == SQLGlotTokenType.L_PAREN
                            and toks[idx - 10].text.upper() == "ROW_NUMBER"
                            and toks[idx - 9].token_type == SQLGlotTokenType.L_PAREN
                            and toks[idx - 8].token_type == SQLGlotTokenType.R_PAREN
                            and toks[idx - 7].token_type == SQLGlotTokenType.OVER
                            and toks[idx - 6].token_type == SQLGlotTokenType.L_PAREN
                            and toks[idx - 5].token_type == SQLGlotTokenType.R_PAREN
                            and toks[idx - 4].token_type == SQLGlotTokenType.DASH
                            and toks[idx - 3].token_type == SQLGlotTokenType.NUMBER
                            and toks[idx - 3].text == "1"
                            and toks[idx - 2].token_type == SQLGlotTokenType.R_PAREN
                            and toks[idx - 1].token_type == SQLGlotTokenType.SLASH
                            and toks[idx + 1].token_type == SQLGlotTokenType.R_PAREN
                            and toks[idx + 2].token_type == SQLGlotTokenType.ALIAS
                            and toks[idx + 3].text.lower() == "__mv_batch_id"
                        ):
                            spans.append((tok.start, tok.end + 1, new_b))
                    if not spans:
                        return text
                    parts: List[str] = []
                    cursor = 0
                    for st, en, rep in spans:
                        parts.append(text[cursor:st])
                        parts.append(rep)
                        cursor = en
                    parts.append(text[cursor:])
                    return "".join(parts)

                return [_rewrite_batch_tokens(s) for s in self.incremental_populate_sqls]
            return list(self.incremental_populate_sqls)
        if not use_inc and self.full_populate_sqls:
            return list(self.full_populate_sqls)
        return list(self.initial_populate_sqls)

    def create_structure_statements(self) -> List[str]:
        """Returns DDLs to create auxiliary tables, backing table, indexes, and read-only view."""
        if self.sub_plans:
            stmts: List[str] = []
            for sp in self.sub_plans:
                stmts.extend(sp.create_structure_statements())
            return stmts
        stmts = []
        stmts.extend(self.auxiliary_table_ddls)
        stmts.append(self.backing_table_ddl)
        stmts.extend(self.index_ddls)
        if self.reader_view_ddl:
            stmts.append(self.reader_view_ddl)
        stmts.extend(self.readonly_trigger_ddls)
        return stmts

    def all_statements(
        self,
        include_populate: bool = True,
        incremental_backfill: Optional[bool] = None,
        batch_size: Optional[int] = None,
    ) -> List[str]:
        """
        Returns all setup statements in concurrency-safe order:
          1. Backing & auxiliary tables, indexes, read-only user view & write-protection triggers
          2. Atomic maintenance triggers on base tables (installed BEFORE backfill so no concurrent
             base-table DML can be missed while backfill is running)
          3. Initial backfill (single-shot or chunked incremental backfill)
        """
        if self.sub_plans:
            stmts: List[str] = []
            for sp in self.sub_plans:
                stmts.extend(
                    sp.all_statements(
                        include_populate=include_populate,
                        incremental_backfill=incremental_backfill,
                        batch_size=batch_size,
                    )
                )
            return stmts
        stmts = self.create_structure_statements()
        stmts.extend(self.trigger_ddls)
        if include_populate:
            stmts.extend(
                self.get_populate_statements(
                    incremental_backfill=incremental_backfill,
                    batch_size=batch_size,
                )
            )
        return stmts

    def drop_statements(self) -> List[str]:
        """Returns idempotent DROP statements for triggers, functions, view, and backing tables."""
        from .sql_frontend import build_drop_sql

        if self.sub_plans:
            stmts: List[str] = []
            for sp in self.sub_plans:
                stmts.extend(sp.drop_statements())
            return stmts
        stmts = []
        if self.dialect != Dialect.POSTGRES:
            for t_name in self.trigger_names:
                stmts.append(build_drop_sql("TRIGGER", t_name, dialect=self.dialect, allow_qualified=False))
        for fn_name in self.function_names:
            stmts.append(f"DROP FUNCTION IF EXISTS {fn_name if '(' in fn_name else fn_name + '()'} CASCADE;")
        stmts.append(build_drop_sql("VIEW", self.view_name, dialect=self.dialect, allow_qualified=False))
        stmts.append(build_drop_sql("TABLE", self.backing_table_name, dialect=self.dialect, allow_qualified=False))
        for aux_t in self.auxiliary_table_names:
            stmts.append(build_drop_sql("TABLE", aux_t, dialect=self.dialect, allow_qualified=False))
        return stmts

    def render_sql_script(
        self,
        include_populate: bool = True,
        incremental_backfill: Optional[bool] = None,
        batch_size: Optional[int] = None,
    ) -> str:
        if self.sub_plans:
            return "\n".join(
                sp.render_sql_script(
                    include_populate=include_populate,
                    incremental_backfill=incremental_backfill,
                    batch_size=batch_size,
                )
                for sp in self.sub_plans
            )
        use_inc = self.incremental_backfill if incremental_backfill is None else incremental_backfill
        eff_batch = self.batch_size if batch_size is None else batch_size
        pop_stmts = self.get_populate_statements(
            incremental_backfill=use_inc,
            batch_size=eff_batch,
        )
        bf_label = f"incremental (batch_size={eff_batch})" if use_inc else "full"
        eng_label = f" | Engine: {self.engine_version.label}" if self.engine_version else ""
        c = _sql_comment_text
        lines: List[str] = [
            "-- =============================================================================",
            f"-- Incremental Materialized View: {c(self.view_name)} (logical: {c(self.logical_view_name)})",
            f"-- Backing Table: {c(self.backing_table_name)}",
            f"-- Base Tables: {c(', '.join(self.view_spec.referenced_tables))} | Dialect: {self.dialect.value}{eng_label} | Strategy: {self.strategy.value} | Backfill: {bf_label}",
            "-- =============================================================================",
        ]
        if self.limitations:
            lines.append("-- WARNING (Ignored Engine/View Limitations):")
            for lim in self.limitations:
                lines.append(f"--   * [{c(lim.code)}] {c(lim.description)}")
        lines.append("")
        from .name_binding import pg_script_pin_statements

        pin = pg_script_pin_statements() if self.dialect == Dialect.POSTGRES else None
        if pin:
            lines.append("-- 0. Pin the search_path the maintenance functions record")
            lines.extend([pin[0], ""])
        lines.append("-- 1. Internal Backing Table")
        for aux in self.auxiliary_table_ddls:
            lines.append(aux)
        lines.append(self.backing_table_ddl)
        lines.append("")
        if self.index_ddls:
            lines.append("-- 2. Indexes")
            for idx_ddl in self.index_ddls:
                lines.append(idx_ddl)
            lines.append("")
        if self.reader_view_ddl or self.readonly_trigger_ddls:
            lines.append("-- 3. Read-Only User View & Write-Protection Triggers")
            if self.reader_view_ddl:
                lines.append(self.reader_view_ddl)
            for rt in self.readonly_trigger_ddls:
                lines.append(rt)
            lines.append("")
        lines.append("-- 4. Atomic Maintenance Triggers (Installed Before Backfill)")
        for trig in self.trigger_ddls:
            lines.append(trig)
            lines.append("")
        if include_populate and pop_stmts:
            lines.append(
                f"-- 5. Initial Backfill ({'Incremental Batched' if use_inc else 'Full'})"
            )
            for pop in pop_stmts:
                lines.append(pop)
            lines.append("")
        if pin:
            lines.extend([pin[1], ""])
        return "\n".join(lines)


def _sql_comment_text(text: str) -> str:
    """``text`` for a ``--`` comment line: every character that could end the
    line (names and messages may hold them, e.g. a quoted view name with a
    newline) written as an escape, so nothing after it runs as SQL."""
    out = []
    for ch in text:
        if ch == "\\" or len(("a" + ch + "a").splitlines()) > 1:
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


@dataclass
class ViewDiff:
    view_name: str
    status: str  # "CREATE", "REPLACE", "ALTER", "DROP", "NOOP"
    has_changes: bool
    strategy: Optional[str]
    current_strategy: Optional[str]
    signature_hash: Optional[str]
    current_signature_hash: Optional[str]
    diagnostics: Optional[PlanDiagnostics]
    pending_ddls: List[str]
    pending_changes: Dict[str, Any]
    summary: str
    plan: Optional[MaterializedViewPlan] = None
    action: str = ""

    def __post_init__(self) -> None:
        if not self.action:
            self.action = self.status

    def _strategy_diagnostics(self) -> List[Diagnostic]:
        """Fallback/relaxation diagnostics for the selected plan.

        NOTE recommendations are already represented by PlanDiagnostics.details
        and rendered in the dedicated Recommendations section; keep them out of
        this list to avoid duplicate output.
        """
        if self.plan is None:
            return []
        return [d for d in self.plan.strategy_diagnostics if d.severity != DiagnosticSeverity.NOTE]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "view_name": self.view_name,
            "status": self.status,
            "action": self.action,
            "has_changes": self.has_changes,
            "strategy": self.strategy,
            "current_strategy": self.current_strategy,
            "signature_hash": self.signature_hash,
            "current_signature_hash": self.current_signature_hash,
            "diagnostics": self.diagnostics.to_dict() if self.diagnostics else None,
            "strategy_diagnostics": [d.to_dict() for d in self._strategy_diagnostics()],
            "pending_changes": self.pending_changes,
            "pending_ddls": list(self.pending_ddls),
            "summary": self.summary,
            "strategy_diagnostics": [d.to_dict() for d in self.strategy_diagnostics()],
        }

    def strategy_diagnostics(self) -> List[Any]:
        plan = getattr(self, "plan", None)
        return list(getattr(plan, "strategy_diagnostics", None) or [])

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def keys(self):
        return self.to_dict().keys()

    def values(self):
        return self.to_dict().values()

    def items(self):
        return self.to_dict().items()

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict()

    def __iter__(self):
        return iter(self.to_dict())

    def render_text(self) -> str:
        lines: List[str] = [f"[{self.status}] {self.view_name}"]
        for d in self.strategy_diagnostics():
            lines.append(f"  Diagnostic [{d.code}]: {d.message}")
        if self.diagnostics:
            tier_str = f"Tier {self.diagnostics.tier}"
            mode_str = f" ({self.diagnostics.algebraic_mode})" if self.diagnostics.algebraic_mode else ""
            lines.append(f"  Strategy: {self.diagnostics.strategy} ({tier_str}{mode_str})")
            if self.diagnostics.selection_reason:
                lines.append(f"  Selection Reason: {self.diagnostics.selection_reason}")
            if self.diagnostics.fallback_reason:
                lines.append(f"  Fallback Reason:  {self.diagnostics.fallback_reason}")
            if self.diagnostics.engine_limitations:
                lines.append(f"  Limitations ({len(self.diagnostics.engine_limitations)}):")
                for lim in self.diagnostics.engine_limitations:
                    lines.append(f"    * [{lim['code']}] {lim['description']}")
            recs = list((self.diagnostics.details or {}).get("recommendations") or ())
            if recs:
                lines.append(f"  Recommendations ({len(recs)}):")
                for rec in recs:
                    lines.append(f"    * [{rec['code']}] {rec['message']}")
            perf_notes = list((self.diagnostics.details or {}).get("performance_notes") or ())
            if perf_notes:
                lines.append(f"  Performance Notes ({len(perf_notes)}):")
                for note in perf_notes:
                    lines.append(f"    * {note}")

        strategy_diagnostics = self._strategy_diagnostics()
        if strategy_diagnostics:
            lines.append(f"  Strategy Diagnostics ({len(strategy_diagnostics)}):")
            for diagnostic in strategy_diagnostics:
                lines.append(f"    * {diagnostic}")

        if self.status == "NOOP":
            lines.append("  Status: Up to date; no pending changes.")
            return "\n".join(lines)

        lines.append(f"  Summary: {self.summary}")
        lines.append("  Pending Changes:")
        bt = self.pending_changes.get("backing_table", {})
        if bt:
            act = bt.get("action", "")
            lines.append(f"    Backing Table: {bt.get('name')} [{act}]")
        rv = self.pending_changes.get("reader_view", {})
        if rv:
            act = rv.get("action", "")
            lines.append(f"    Reader View:   {rv.get('name')} [{act}]")
        trigs = self.pending_changes.get("triggers", {})
        if trigs.get("to_create"):
            lines.append(f"    Triggers to Create ({len(trigs['to_create'])}):")
            for t in trigs["to_create"]:
                lines.append(f"      + {t}")
        if trigs.get("to_drop"):
            lines.append(f"    Triggers to Drop ({len(trigs['to_drop'])}):")
            for t in trigs["to_drop"]:
                lines.append(f"      - {t}")
        idxs = self.pending_changes.get("indexes", {})
        if idxs.get("to_create"):
            lines.append(f"    Indexes to Create ({len(idxs['to_create'])}):")
            for idx in idxs["to_create"]:
                lines.append(f"      + {idx}")
        if idxs.get("to_drop"):
            lines.append(f"    Indexes to Drop ({len(idxs['to_drop'])}):")
            for idx in idxs["to_drop"]:
                lines.append(f"      - {idx}")
        if self.pending_ddls:
            lines.append(f"  Pending DDL Statements: {len(self.pending_ddls)} statement(s)")
        return "\n".join(lines)


class ViewDiffReport(dict):
    """
    Mapping of view_name -> ViewDiff, with helper methods for inspection,
    JSON serialization, and text rendering.
    """

    def __init__(self, diffs: Dict[str, ViewDiff]) -> None:
        super().__init__(diffs)

    @property
    def has_changes(self) -> bool:
        return any(d.has_changes for d in self.values())

    @property
    def counts(self) -> Dict[str, int]:
        c = {"CREATE": 0, "REPLACE": 0, "ALTER": 0, "DROP": 0, "NOOP": 0}
        for d in self.values():
            st = d.status.upper()
            c[st] = c.get(st, 0) + 1
        return c

    def to_dict(self) -> Dict[str, Any]:
        return {
            "views": {name: diff.to_dict() for name, diff in self.items()},
            # Strategy diagnostics of every view (matview.diagnostics).
            "diagnostics": [d.to_dict() for diff in self.values() for d in diff.strategy_diagnostics()],
            "summary": {
                "total_views": len(self),
                "has_changes": self.has_changes,
                "counts": self.counts,
            },
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def render_text(self) -> str:
        lines: List[str] = [
            f"=== Matview Diff: {len(self)} view(s) inspected ===",
            "",
        ]
        for name, diff in self.items():
            lines.append(diff.render_text())
            lines.append("")
        lines.append("-" * 78)
        c = self.counts
        changed = sum(1 for d in self.values() if d.has_changes)
        lines.append(
            f"Summary: {changed} view(s) with pending changes "
            f"({c['CREATE']} CREATE, {c['REPLACE']} REPLACE, {c['ALTER']} ALTER, {c['DROP']} DROP, {c['NOOP']} NOOP)"
        )
        return "\n".join(lines)


# -----------------------------------------------------------------------------
# Typed Immutable Compilation Intermediate Representation
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class LogicalIR:
    """Engine-independent, immutable relational & aggregate representation."""

    raw_view: ViewSpec
    view: ViewSpec
    logical_view_name: str
    db_view_name: str
    primary_schema: Optional[TableSchema]
    working_select_items: Tuple[SelectItem, ...]
    compound_reader_exprs: Tuple[Tuple[str, str], ...]
    extra_having_select_items: Tuple[SelectItem, ...]
    rewritten_having_clause: Optional[str]
    decomposed_ok: bool
    effective_group_by_exprs: Tuple[str, ...]
    user_indexes: Tuple[ViewIndexSpec, ...] = ()
    setop_pk_cols: Tuple[str, ...] = ()
    union_all_inner_sql: Optional[str] = None
    union_all_sub_alias: str = "__mv_u"
    union_all_branch_specs: Tuple[ViewSpec, ...] = ()
    uall_has_nullable_grp: Optional[bool] = None
    uall_orig_grp_exprs: Optional[Tuple[str, ...]] = None
    uall_grp_alias_map: Optional[Mapping[str, str]] = None
    uall_orig_item_map: Optional[Mapping[int, SelectItem]] = None
    # View-output type of each group key (aligned with effective_group_by_exprs)
    # where it differs from what the current context infers (UNION ALL branches).
    group_key_types: Optional[Tuple[Optional[str], ...]] = None
    # ``{table: schema}`` of the source reads `name_binding.qualify_pg_view_sources`
    # schema-qualified in ``raw_view``/``view`` (PostgreSQL); empty when none.
    bound_sources: Tuple[Tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "working_select_items", "compound_reader_exprs", "extra_having_select_items",
            "effective_group_by_exprs", "user_indexes", "setop_pk_cols", "union_all_branch_specs",
        ):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if self.uall_orig_grp_exprs is not None:
            object.__setattr__(self, "uall_orig_grp_exprs", _deep_freeze(self.uall_orig_grp_exprs))
        if self.uall_grp_alias_map is not None:
            object.__setattr__(self, "uall_grp_alias_map", _deep_freeze(self.uall_grp_alias_map))
        if self.uall_orig_item_map is not None:
            object.__setattr__(self, "uall_orig_item_map", _deep_freeze(self.uall_orig_item_map))

    def with_updates(self, **changes: Any) -> "LogicalIR":
        return replace(self, **changes)


@dataclass
class CompileUsage:
    """What the SQL generated for one view uses, recorded by the code that emits
    it. Shared (by reference) by every compiler derived from one
    `CompilationContext` (`with_ir` / `with_updates`), so a statement built by a
    derived compiler is recorded for the plan that includes it."""

    # PostgreSQL: some statement calls the view's canonical-key-text function
    # (`_pg_key_text_fn`), so the plan creates it.
    pg_key_text_fn: bool = False
    # The base tables maintenance triggers were emitted on
    # (`_emit_dialect_triggers_for_table`), in emission order.
    trigger_tables: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class CompilationContext:
    """Immutable compilation context threaded between planner, rules, and codegen."""

    schemas: Mapping[str, TableSchema]
    schemas_lower: Mapping[str, TableSchema]
    engine_version: EngineVersion
    dialect: Dialect
    subdialect: EngineSubdialect
    ignore_limitations: bool
    object_prefix: str
    incremental_backfill: bool
    batch_size: int
    strict: bool
    watermark_catalog_table: Optional[str]
    pg_fillfactor: Optional[int]
    limitations: Tuple[TransparencyLimitation, ...]
    strategy: MaintenanceStrategy
    alg_mode: str
    ir: LogicalIR
    # Limitation codes explicitly accepted by the caller (accept_limitations).
    accepted_limitations: Tuple[str, ...] = ()
    # PostgreSQL catalog table used to fence pre-repair REPEATABLE READ /
    # SERIALIZABLE snapshots inside statement-level maintenance triggers.
    repair_fence_catalog_table: Optional[str] = None
    # SQLite: opt in to STRICT backing/auxiliary tables where every column type is provable.
    sqlite_strict_backing: bool = False
    # SQLite: WITHOUT ROWID for narrow NOT NULL-keyed tables (default); False keeps every rowid.
    sqlite_without_rowid: bool = True
    usage: CompileUsage = field(default_factory=CompileUsage, compare=False)
    # Strategy diagnostics of this view, and the codes not to emit as warnings.
    strategy_diagnostics: Tuple[Any, ...] = ()
    silence_diagnostics: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "schemas", _deep_freeze(self.schemas))
        object.__setattr__(self, "schemas_lower", _deep_freeze(self.schemas_lower))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "accepted_limitations", tuple(self.accepted_limitations))

    def with_ir(self, **ir_changes: Any) -> "CompilationContext":
        return replace(self, ir=self.ir.with_updates(**ir_changes))

    def with_updates(self, **changes: Any) -> "CompilationContext":
        return replace(self, **changes)
