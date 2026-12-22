"""Database lifecycle manager: catalog, backfill, schema drift, migration, bulk changes, and diffs."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import functools
import hashlib
import json
import random
import re
import sqlite3
import sys
import time
import uuid
import warnings
from typing import AbstractSet, Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType
from sqlalchemy.engine import Engine as _SAEngine

from .compiler import IncrementalViewCompiler
from .native_functions import (
    apply_catalog_classification,
    catalog_set_returning_functions,
    classify as classify_native_functions,
    enforce_pg_function_volatility,
    overridden_modelled_functions,
    set_returning_functions,
    unclassified_calls,
    with_sqlite_builtin_functions,
    with_sqlite_function_classes,
)
from .bound_sql import BoundSQL, Slot, bound_sql
from .connectivity import (
    connect_database_via_sqlalchemy,
    dbapi_connection_layers,
    dbapi_transaction_state,
    detect_engine_version,
    introspect_database_schemas,
    introspect_plain_views,
    unwrap_dbapi_connection,
    with_probed_pg_nondet_collations,
)
from .name_binding import mysql_creates_temporary_table, pg_pinned_search_path
from .engines import (
    DEFAULT_OBJECT_PREFIX,
    normalize_object_prefix,
    ascii_fold,
    Dialect,
    EngineSubdialect,
    EngineVersion,
    PER_CODE_OPT_IN_LIMITATIONS,
    UnsupportedMaterializedViewError,
    _sqlglot_dialect,
    parse_engine_version,
    with_probed_mysql_collation,
    with_probed_sqlite_statistics,
)
from .logical_ir import (
    MYSQL_PINNED_SESSION_SETTINGS,
    union_session_pins,
    ColumnDef,
    MaterializedViewPlan,
    TableSchema,
    ViewDiff,
    ViewDiffReport,
    ViewIndexSpec,
    ViewSpec,
)
from . import binding, view_drop
from .view_drop import DropObject, UnsafeDropError
from .sql_frontend import (
    _extract_created_object,
    _split_top_level,
    _strip_outer_ident_quotes,
    _strip_sql_comments,
    build_alter_rename_table_sql,
    build_drop_sql,
    parse_plain_views,
    parse_sql_ast,
    parse_table_schema,
    parse_view_definition,
    parse_view_definitions,
    parse_view_index_spec,
    pg_offline_nondet_collations,
    pg_type_ref,
    quote_sql_identifier,
)

# Bump whenever generated maintenance SQL changes in a way that existing
# installations must be rebuilt for (signature mismatch -> rebuild).
# 2: SQLite exact SUM/TOTAL/AVG maintenance (native recompute of groups
#    holding non-INTEGER values; join/UNION ALL native recompute).
# 3: SQLite UPDATE triggers also fire when only the storage class of a
#    referenced column changes (INTEGER 3 -> REAL 3.0 in a BLOB column).
# 4: SQLite no-affinity (BLOB) storage for MIN/MAX, group keys, DISTINCT aux
#    values, set-ops, and computed expressions; canonicalized numeric __mv_pk
#    keys and surviving group-key representative refresh.
# 5: Tier 2 outer-join group scoping refreshes matched and NULL-extended groups
#    (including COALESCE/expression keys, chained outer joins, self-joins, and
#    PostgreSQL statement-level triggers).
# 6: Bag-projection and nullable-PK UNION ALL reader views expand __mv_row_count
#    multiplicity, preserve exact SQLite/PostgreSQL row-identity keys, pre-aggregate
#    initial/chunk population, use non-null SQLite rowid for nullable-PK backfill,
#    and track all hashed columns in UPDATE triggers.
# 7: dialect-native statistical aliases and native result representation
#    (trigger/reader-only changes).
# 8: Watermark-gated backfill UPDATE triggers always track the watermark/backfill
#    range key (including unreferenced integer PKs and unshadowed SQLite rowid
#    aliases) and strictly validate integer PK / WITHOUT ROWID eligibility.
# 9: PostgreSQL join views serialize concurrent writers across sources via the
#    per-view lock table and fixed-width view-hash trigger prefixes.
# 10: PostgreSQL group-scoped lock tables use bounded hash buckets (1..1024)
#     with fillfactor = 50 and full-bucket whole-view locks instead of FOR SHARE
#     on row 0 (eliminating unbounded lock-row growth and MultiXactId churn).
# 11: PostgreSQL canonical keys support composites and multiranges, targetlist
#     array unnest preserves composite elements, container nullness uses
#     IS [NOT] DISTINCT FROM NULL for partially-/all-NULL composites, and
#     registration probes refuse unsupported key types/collations up front.
# 12: PostgreSQL Stage 3 multi-source statement maintenance via BEFORE/AFTER
#     bracket and inclusion-exclusion reconciliation.
# 13: Fail-closed incremental backfill: triggers gate on unclaimed
#     (backfill_cursor_pk IS NULL, backfill_active = 1) watermarks across all
#     dialects, and PostgreSQL watermark predicates take FOR SHARE on matched
#     catalog rows to coordinate with chunk advances against phantom inserts.
# 14: Stage 4 lean row-trigger bodies on SQLite, MySQL, and MariaDB: key-scoped
#     join empty-group deletes, inlined join delta triggers (dropping single-row
#     derived tables and redundant GROUP BY), reader-view derived AVG, VALUES
#     upserts without SELECT/FROM DUAL WHERE TRUE, and same-group UPDATE fast paths.
# 15: PostgreSQL manager-installed statement triggers fence REPEATABLE READ /
#     SERIALIZABLE snapshots against repair_view(), rebuild, and backfill via
#     SELECT ... FOR SHARE on the view's catalog row (raising 40001 on stale
#     or missing catalog visibility; zero locks under READ COMMITTED).
# 16: MySQL/MariaDB READ COMMITTED/SERIALIZABLE maintenance and repair_view()
#     base-table locking (#301).
# 17: PostgreSQL source-table maintenance triggers are ENABLE ALWAYS (they fire
#     under session_replication_role = replica); drift requires tgenabled = 'A'.
# 18: SQLite matview-owned tables are WITHOUT ROWID whenever they have a NOT NULL
#     non-rowid PRIMARY KEY and narrow rows (not only composite keys), and may be
#     STRICT (opt-in sqlite_strict_backing).
# 19: PostgreSQL cross-branch UNION/INTERSECT/EXCEPT type widening and trigger
#     coercion (mixed-dimension arrays, BIT/VARBIT, temporal/network/collation
#     widening, branch-expression casts before canonical key hashing, BPCHAR
#     surviving-representative refresh via ROW(...)::pg_catalog.text, and
#     DISTINCT ON branch-0 representative selection for array INTERSECT/EXCEPT).
# 20: PostgreSQL statement-level BEFORE/AFTER re-entrancy bracket reconciles
#     nested same-table DML (user AFTER/BEFORE ROW triggers, alphabetically-
#     earlier AFTER STATEMENT triggers, and self-referencing FK cascades)
#     without double-counting or dropping new groups.
# 21: MariaDB UPDATE IGNORE maintenance guards for nullable UNIQUE keys,
#     keyless FK tables, partitioned tables, and TIMESTAMP(n) identity checks.
# 22: PostgreSQL representation-tie refresh for set operations, DISTINCT, and
#     GROUP BY on ctid-moving UPDATEs and different-representation INSERTs.
# 23: PostgreSQL json_agg/array_agg materialization: default function output
#     column names, positional Tier 2/3 derived-table column bindings, exact
#     array/json expression/window/CTE/collation typing, and ROW(...)::text
#     ordering for non-btree offset-batch backfill columns.
# 24: SQLite cascading-FK-coupled join views use per-event parent rebuilds
#     instead of falling back to full refresh.
# 25: SQLite STRICT INT/INTEGER SUM/TOTAL/AVG omit redundant approximate-value
#     counters while retaining exact-fold dirty recomputation for overflow/precision.
# 26: SQLite SUM never raises at write time: stored SUMs are computed without
#     raising (certain value, or an exact scan-order replay); a raising group
#     stores TOTAL plus a raise flag (single table; join/UNION ALL: a RAISE
#     marker) and the reader view raises "integer overflow".
# 27: PostgreSQL statement triggers fold BIT_XOR from the transition deltas
#     instead of recomputing the group after a retraction.
# 28: MySQL multi-source (join) triggers reject READ COMMITTED writes.
# 29: MySQL join triggers match backing rows with `<=>` (cached-trigger retry corruption).
# 30: MySQL/MariaDB nullable group-key text encodes non-character keys in the
#     view-output type (UNION ALL / set-operation widened types, IEEE signed
#     zero folded, DATETIME/TIME at precision 6, TIMESTAMP as its epoch); MySQL
#     FLOAT/DOUBLE keys refresh their shown +0/-0 from surviving members.
# 31: SQLite VAR_*/STDDEV_* are correctly rounded (exact rational multi-limb evaluation).
# 32: SQLite database-side writer guards requiring recursive_triggers=ON on
#     every connection that can modify a maintained source table.
# 33: Qualifier-aware _group_col_alias for multi-table same-name join keys, and
#     explicit left-operand COLLATE BINARY wrapping on SQLite spelling refreshes.
# 34: MySQL/MariaDB locking reads (LOCK IN SHARE MODE) on JOIN, UNION ALL,
#     Tier 2 group-scoped, and Tier 3 full-refresh trigger recomputes.
# 35: PostgreSQL 15+ native collation-aware incremental maintenance for
#     nondeterministic collations (UNIQUE NULLS NOT DISTINCT backing/aux keys,
#     IS NOT DISTINCT FROM key matching, surviving representative refresh,
#     hash_record_extended group-lock buckets, and pg_collation_for key probes),
#     index-usable NULL-safe key and source-row matches, grouped expressions over
#     re-spellable keys taken from the key's member row, and derived collations
#     on collatable backing columns.
# 36: Backing column types of set-operation columns and scalar subqueries are
#     resolved per query scope; plan-dependent floating-point aggregates are
#     refused by default (opt-in maintains them by an exact full refresh).
# 37: PostgreSQL functions record a pinned search_path and read sources
#     schema-qualified; MySQL/MariaDB triggers first fail a write when a
#     TEMPORARY table hides a table they name.
# 38: MySQL/MariaDB database-qualified column references (db.table.col) are
#     stripped on the AST after refusing shadowed items, so triggers bind to
#     NEW/OLD instead of db.NEW/db.OLD.
# 39: PostgreSQL DISTINCT ON parses projections past ON (...) and routes to
#     full refresh of the original query; SQLite multi-argument scalar min/max
#     are classified by arity (never as aggregates) across parsing, compound
#     decomposition, and integer proofs.
# 40: Maintenance triggers go on the tables the engine reports the view reads
#     (matview.binding) and watch the columns it reports read; a view whose
#     tables matview's own reading resolves differently is a full refresh.
# 41: SQLite SUM overflow hardening: scan-order-safe separate positive/negative
#     integer fold bounds (__mv_sumpos_* < 2**63 - 1, __mv_sumneg_* < 2**63 - 1)
#     and non-raising Tier 1 SUM(DISTINCT ...) resolution; an UPDATE of the
#     rowid, primary key or an indexed column reaches the trigger of a
#     SUM/TOTAL/AVG view (it reorders the native scan).
MATVIEW_GENERATOR_VERSION = "41"


def _definition_digest(select_sql: str, dialect: Dialect = Dialect.SQLITE) -> str:
    """Digest of a view's SELECT (comments and whitespace normalized), used to
    bind accepted limitation codes to the definition they were accepted for.
    A plain hash, not a MAC: it prevents accidental reuse of an acceptance for
    another definition; anyone who can write the catalog can recompute it."""
    norm = re.sub(
        r"\s+", " ", _strip_sql_comments(select_sql or "", dialect=dialect)
    ).strip().rstrip(";").strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _stored_select_sql(view_sql: str) -> str:
    """The SELECT of a catalog ``view_sql`` (as written by
    ``_serialize_view_sql_with_indexes``: ``CREATE VIEW n AS <select>;``
    followed by optional ``CREATE INDEX`` lines)."""
    first = re.split(r";\s*\n\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", view_sql or "", maxsplit=1, flags=re.IGNORECASE)[0]
    ident_pat = r'(?:"(?:""|[^"])+"|`(?:``|[^`])+`|\[[^\]]+\]|\S+)'
    m = re.match(rf"\s*CREATE\s+VIEW\s+{ident_pat}\s+AS\s+(.*)$", first, flags=re.IGNORECASE | re.DOTALL)
    return m.group(1) if m else first

# How to repopulate a view whose pk-range backfill is incomplete.
_REPAIR_GUIDANCE = (
    "to (re)populate from scratch use register_view(..., force_rebuild=True), "
    "drop_view() + register_view(), or repair_view()."
)


def _quote_postgres_fallback_table(ref_t: str) -> Tuple[Tuple[str, str, str], str]:
    """Quote a fallback table reference (possibly schema-qualified or containing
    literal dots) for PostgreSQL and return ``((table_key, schema_key, catalog_key), sql_ref)``."""
    try:
        parts = [p.strip() for p in _split_top_level(ref_t, ".", dialect=Dialect.POSTGRES) if p.strip()]
    except sqlglot.errors.SqlglotError:
        parts = [ref_t.strip()] if ref_t.strip() else []
    quoted_parts = [quote_sql_identifier(p, Dialect.POSTGRES, allow_qualified=False) for p in parts]
    raw_keys = [
        p[1:-1].replace('""', '"') if len(p) >= 2 and p[0] == '"' and p[-1] == '"' else p.lower()
        for p in parts
    ]
    if len(raw_keys) == 1:
        key = (raw_keys[0], "", "")
    elif len(raw_keys) == 2:
        key = (raw_keys[1], raw_keys[0], "")
    else:
        key = (raw_keys[-1], raw_keys[-2], raw_keys[-3])
    return key, ".".join(quoted_parts)


def _pg_quote_exact(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _postgres_base_table_lock_targets(
    plan: Any,
    *,
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
) -> List[str]:
    """Return deduplicated, deterministically ordered PostgreSQL LOCK TABLE targets
    for every base table of ``plan`` (and its sub-plans): the engine's
    dependencies (``ViewSpec.engine_tables``), schema-qualified; a
    partitioned table stands for its partitions (LOCK TABLE recurses). A plan
    compiled without a server (an emulation) locks matview's own
    ``referenced_tables`` instead.

    Targets are sorted primarily by table name, then schema, so lock
    acquisition order is one total order over all views.
    """
    sub_plans = list(getattr(plan, "sub_plans", None) or ())
    plans = sub_plans if sub_plans else [plan]
    internal_prefixes = tuple({p.lower() for p in (object_prefix, DEFAULT_OBJECT_PREFIX, "__mv_") if p})
    targets_by_key: Dict[Tuple[str, str, str], str] = {}

    for sp in plans:
        vs = getattr(sp, "view_spec", None)
        if vs is None:
            continue
        if vs.engine_tables:
            for schema, name, kind in vs.engine_tables:
                if kind != "partition":
                    targets_by_key.setdefault((name, schema, ""), f"{_pg_quote_exact(schema)}.{_pg_quote_exact(name)}")
            continue
        for ref_t in getattr(vs, "referenced_tables", ()) or ():
            ref_s = str(ref_t).strip()
            if not ref_s:
                continue
            leaf = ref_s.rsplit(".", 1)[-1].strip('"').lower()
            if leaf.startswith(internal_prefixes):
                continue
            key, sql_ref = _quote_postgres_fallback_table(ref_s)
            if key not in targets_by_key:
                targets_by_key[key] = sql_ref

    return [sql_ref for _, sql_ref in sorted(targets_by_key.items())]


def _mysql_base_table_lock_stmts(
    plan: Any,
    *,
    schemas: Optional[Dict[str, TableSchema]] = None,
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
    current_db: Optional[str] = None,
    foreign_schema: Optional[Callable[[str, str], Optional[TableSchema]]] = None,
) -> List[str]:
    """Return deterministically ordered MySQL/MariaDB InnoDB shared-lock probe
    statements (`LOCK IN SHARE MODE`) for every base table of ``plan``: the
    engine's dependencies (``ViewSpec.engine_tables``), or matview's own
    ``referenced_tables`` for a plan compiled without a server (an emulation).

    Under a transaction-local ``REPEATABLE READ`` snapshot, scanning each base
    table's clustered index with ``LOCK IN SHARE MODE`` acquires next-key shared
    locks over every row, gap, and supremum — serializing ``repair_view()`` with
    concurrent writers under ``READ COMMITTED``, ``REPEATABLE READ``, and
    ``SERIALIZABLE`` regardless of ``binlog_format`` (``ROW``/``MIXED``/``STATEMENT``).

    ``schemas`` describes the current database ``current_db``: a table qualified with
    that database is the same table as the unqualified one (same dedup key, same probe).
    A table of another database is described by ``foreign_schema(db, table)`` when
    given; only when its keys stay unknown does it get the generic probe, which scans
    the smallest index and so does not lock every row (it can miss writers touching
    only non-indexed columns).
    """
    sub_plans = list(getattr(plan, "sub_plans", None) or ())
    plans = sub_plans if sub_plans else [plan]
    internal_prefixes = tuple({p.lower() for p in (object_prefix, DEFAULT_OBJECT_PREFIX, "__mv_") if p})
    # Map (db, table) exactly as written -> (leaf_table_name, sql_table_ref).  Never case-fold:
    # with lower_case_table_names=0 `ca_x` and `CA_x` are different tables, and a (db, table)
    # pair must keep its qualifier (`other.xt` is not `xt`).  On case-insensitive servers the
    # worst case is a duplicate (harmless) shared lock on the same table.
    targets_by_key: Dict[Tuple[str, str], Tuple[str, str]] = {}

    for sp in plans:
        vs = getattr(sp, "view_spec", None)
        if vs is None:
            continue
        if vs.engine_tables:
            for schema, name, _kind in vs.engine_tables:  # MySQL/MariaDB partitions are not tables
                db_key = "" if current_db is None or schema == current_db else schema
                q_ref = quote_sql_identifier(name, Dialect.MYSQL, allow_qualified=False)
                if db_key:
                    q_ref = f"{quote_sql_identifier(schema, Dialect.MYSQL, allow_qualified=False)}.{q_ref}"
                targets_by_key.setdefault((db_key, name), (name, q_ref))
            continue
        for ref_t in getattr(vs, "referenced_tables", ()) or ():
            ref_s = str(ref_t).strip()
            if not ref_s:
                continue
            parts: List[str] = []
            for raw_p in ref_s.split("."):
                sp_p = raw_p.strip()
                if not sp_p:
                    continue
                if len(sp_p) >= 2 and sp_p[0] == "`" and sp_p[-1] == "`":
                    sp_p = sp_p[1:-1].replace("``", "`")
                parts.append(sp_p)
            if not parts:
                continue
            leaf = parts[-1]
            if leaf.lower().startswith(internal_prefixes):
                continue
            db_key = parts[-2] if len(parts) >= 2 else ""
            if current_db is not None and db_key == current_db:
                db_key = ""
            q_ref = ".".join(quote_sql_identifier(p, Dialect.MYSQL) for p in parts)
            key = (db_key, leaf)
            if key not in targets_by_key:
                targets_by_key[key] = (leaf, q_ref)

    stmts: List[str] = []
    for (db_key, _), (leaf_name, q_tbl) in sorted(targets_by_key.items()):
        # `schemas` only describes the current database; another database is looked up per table
        # and a name that is ambiguous between tables differing only in case stays unknown.
        ts: Optional[TableSchema] = None
        if db_key:
            ts = foreign_schema(db_key, leaf_name) if foreign_schema is not None else None
        elif schemas:
            ts = schemas.get(leaf_name)
            if ts is None:
                same_name = [v for k, v in schemas.items() if k.lower() == leaf_name.lower()]
                ts = same_name[0] if len(same_name) == 1 else None
        # Check `ts.pk_columns` (populated iff a genuine PRIMARY index exists),
        # NOT `c.primary_key`: MySQL/MariaDB information_schema.columns marks
        # the first UNIQUE NOT NULL index as COLUMN_KEY='PRI' even when no
        # PRIMARY index exists, where FORCE INDEX (PRIMARY) raises Error 1176.
        if ts is not None and ts.pk_columns:
            stmts.append(f"SELECT COUNT(*) FROM {q_tbl} FORCE INDEX (PRIMARY) LOCK IN SHARE MODE;")
        elif ts is not None and ts.columns:
            # Portable null counter (``ISNULL()`` is MySQL-only and breaks the offline
            # SQLite-backed adapter that replays this statement).
            col_terms = " + ".join(
                f"(CASE WHEN {quote_sql_identifier(c, Dialect.MYSQL)} IS NULL THEN 1 ELSE 0 END)"
                for c in ts.columns
            )
            stmts.append(f"SELECT SUM({col_terms}) FROM {q_tbl} LOCK IN SHARE MODE;")
        else:
            stmts.append(f"SELECT COUNT(*) FROM {q_tbl} LOCK IN SHARE MODE;")
    return stmts


class BackfillInterruptedError(RuntimeError):
    """An incremental backfill cannot (or did not) complete safely.

    Raised (fail-closed) when a non-snapshot pk-range backfill fails after it
    committed its active watermark, and when a backfill is requested for a
    view whose catalog watermark shows a backfill that is in progress,
    interrupted, or already completed. In all of these cases the materialized
    contents are only correct relative to that watermark: the watermark is
    left untouched (so triggers keep excluding the unfolded range) and nothing
    is resumed or re-folded automatically, because re-folding committed
    chunks double-counts. Repair explicitly with
    ``register_view(..., force_rebuild=True)``, ``drop_view()`` followed by
    ``register_view()``, or ``repair_view()`` (see ``repair_view``). The
    underlying error, if any, is ``__cause__``.
    """

    def __init__(
        self,
        view_name: str,
        reason: str,
        cursor_pk: Optional[int] = None,
        max_pk: Optional[int] = None,
    ) -> None:
        self.view_name = view_name
        self.cursor_pk = cursor_pk
        self.max_pk = max_pk
        super().__init__(
            f"Materialized view '{view_name}': {reason} (backfill watermark "
            f"cursor_pk={cursor_pk}, max_pk={max_pk}). Nothing was resumed or re-folded; "
            f"{_REPAIR_GUIDANCE}"
        )


class TransactionOwnershipError(RuntimeError):
    """A manager lifecycle operation refused a connection it cannot own.

    Construction (catalog initialization), ``register_view``, ``sync_views``,
    ``drop_view``, ``apply_schema_ddl``, ``repair_view`` and
    ``backfill_incrementally`` execute DDL and commit their own transactions.
    On a connection that already has an open transaction that would commit
    (or, on MySQL/MariaDB, implicitly commit) the caller's uncommitted work,
    so they refuse before executing any SQL. They also refuse when the driver
    does not report its transaction state, and SQLite connections that use
    Python's PEP 249 ``autocommit`` attribute (``True`` makes ``commit()`` a
    no-op; ``False`` keeps a transaction permanently open).
    """


class UnsafeReplacementError(RuntimeError):
    """Replacing a published materialized view would not be atomic.

    Raised before any change when a complete view would have to be dropped
    before its replacement is fully built: on MySQL/MariaDB (DDL commits
    implicitly) and for replacements populated by an incremental backfill
    (batches commit separately). The published view is left untouched.
    """


class DriftAfterDdlError(RuntimeError):
    """``apply_schema_ddl()`` applied (and committed) the DDL, but registered views are still drifted.

    Unlike ``UnsafeReplacementError`` raised before the DDL runs, nothing here is undone: retrying the
    DDL fails (the objects exist). The message names every view that is still drifted, why it was not
    repaired, and the statement that does repair it.
    """


class BulkChangesConnectionError(RuntimeError):
    """``bulk_changes()`` could not restore its connection's state.

    Raised when rolling back the manager-owned transaction failed, or when
    the MySQL/MariaDB session trigger-bypass flag could not be cleared. The
    connection was closed (the server rolls back its open transaction, so
    nothing half-done is committed and no session keeps skipping
    maintenance) and the manager refuses every later operation.
    """


class BulkChangesTransactionError(RuntimeError):
    """The ``bulk_changes()`` block committed or rolled back the manager's transaction.

    The block must leave transaction control to the manager. Work after the
    unexpected transaction end was rolled back; maintenance was restored and
    the views were refreshed in a new transaction.
    """


class BulkChangesRecoveryError(BulkChangesTransactionError):
    """Restoring maintenance after a block that ended the transaction failed.

    ``view_names`` lists the views left stale by the work the block
    committed; ``repair_view()`` repairs them. Only when their maintenance
    triggers are also missing (SQLite, PostgreSQL ``drop_triggers``) do
    ``check_schema_drift()`` and ``sync_views()`` report them (as
    ``"triggers_missing"``); stale contents alone are not detectable there
    (PostgreSQL session bypass, MySQL/MariaDB), so ``view_names`` is the
    only record.
    """

    def __init__(self, message: str, view_names: Sequence[str]) -> None:
        super().__init__(message)
        self.view_names = list(view_names)


def _manager_owned_operation(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run a public lifecycle method in a transaction the manager owns.

    Nested calls (one lifecycle method calling another) join the outer
    operation's transaction.
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(self: "MaterializedViewManager", *args: Any, **kwargs: Any) -> Any:
            self._require_usable()
            if getattr(self, "_lifecycle_depth", 0):
                return fn(self, *args, **kwargs)
            with self._owned_transaction(name):
                return fn(self, *args, **kwargs)

        return wrapper

    return decorate


def _manager_read_operation(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a read-only public method without leaving a transaction behind.

    When the connection was idle the read transaction the method opened (on
    drivers that open one implicitly) is rolled back; a caller-owned
    transaction is joined and never ended.
    """

    @functools.wraps(fn)
    def wrapper(self: "MaterializedViewManager", *args: Any, **kwargs: Any) -> Any:
        self._require_usable()
        if getattr(self, "_lifecycle_depth", 0):
            return fn(self, *args, **kwargs)
        owned = dbapi_transaction_state(self.conn) is False
        if owned:
            self._capture_bind_session()
        self._lifecycle_depth = 1
        try:
            return fn(self, *args, **kwargs)
        finally:
            self._lifecycle_depth = 0
            if owned and dbapi_transaction_state(self.conn) is True:
                self._rollback()

    return wrapper


class MaterializedViewManager:
    """
    Setup/migration manager that connects to a database (SQLite connection/path or
    PEP-249 DB-API 2.0 connection for PostgreSQL / MySQL) to:
      - Introspect live base table schemas (`fetch_schema`)
      - Maintain a persistent metadata registry (`__matview_catalog`) of installed MVs
      - Safely create, diff, update, or drop materialized views (`register_view`, `sync_views`, `drop_view`)
      - Enforce transparency limitation checks unless `ignore_limitations=True`
        (per-code limitations such as FLOAT_REASSOCIATION_ALLOWED
        only with `accept_limitations=[code, ...]`, stored with each view)
      - Perform incremental (chunked/batched) initial backfills (`backfill_incrementally`)
      - Execute high-throughput multi-statement bulk changes (`bulk_changes`)
    Once setup/backfill finishes, all views and triggers operate 100% natively inside
    the database engine with zero runtime dependency on this manager.
    """

    @staticmethod
    def _connect_database_url(
        conn_or_url: str, dialect: Optional[Dialect] = None
    ) -> Tuple[Any, Dialect]:
        raw_conn, eff_dialect, owned_engine = connect_database_via_sqlalchemy(
            conn_or_url, dialect=dialect
        )
        if owned_engine is not None:
            try:
                setattr(raw_conn, "_matview_sa_engine", owned_engine)
            except Exception:
                pass
        return raw_conn, eff_dialect

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        cur = self.conn.cursor()
        try:
            yield cur
        finally:
            close_fn = getattr(cur, "close", None)
            if callable(close_fn):
                close_fn()

    def __init__(
        self,
        conn_or_url: sqlite3.Connection | str | Any,
        dialect: Optional[Dialect | str | EngineVersion] = None,
        ignore_limitations: bool = False,
        object_prefix: str = DEFAULT_OBJECT_PREFIX,
        strict: bool = False,
        engine_version: Optional[EngineVersion | str] = None,
        skip_ensure_catalog: bool = False,
        pg_fillfactor: Optional[int] = 80,
        sqlite_strict_backing: bool = False,
        sqlite_without_rowid: bool = True,
        accept_limitations: Optional[Sequence[str]] = None,
        silence_diagnostics: Optional[Sequence[str]] = None,
        bind_connect: Optional[Callable[[], Any]] = None,
    ) -> None:
        hint_d: Optional[Dialect] = None
        if isinstance(dialect, Dialect):
            hint_d = dialect
        elif isinstance(dialect, EngineVersion):
            hint_d = dialect.dialect
            if engine_version is None:
                engine_version = dialect
        elif isinstance(dialect, str) and dialect.strip():
            parsed_d = parse_engine_version(dialect)
            hint_d = parsed_d.dialect
            if engine_version is None and (":" in dialect or "-" in dialect or "mariadb" in dialect.lower() or any(ch.isdigit() for ch in dialect.replace("sqlite3", ""))):
                engine_version = parsed_d

        self._lifecycle_depth = 0
        # The caller's search_path while a lifecycle operation pins it (PostgreSQL),
        # and the pinned one.
        self._pg_caller_search_path: Optional[str] = None
        self._pg_pinned_search_path: Optional[str] = None
        self._owned_sa_engine: Optional[_SAEngine] = None
        if isinstance(conn_or_url, str):
            self.conn, inferred_dialect = self._connect_database_url(conn_or_url, hint_d)
            self._owned_sa_engine = getattr(self.conn, "_matview_sa_engine", None)
            self._owns_raw_conn = True
            if hint_d is None or conn_or_url.strip().lower().startswith(("postgresql://", "postgres://", "mysql://", "mariadb://")):
                hint_d = inferred_dialect
        else:
            dbapi_conn, owned_eng, sa_conn, sa_dialect = unwrap_dbapi_connection(conn_or_url)
            self.conn = dbapi_conn
            self._owned_sa_engine = owned_eng
            self._owns_raw_conn = isinstance(conn_or_url, _SAEngine)
            if hint_d is None and sa_dialect is not None:
                hint_d = sa_dialect

        # Catalog initialization executes DDL and commits, and version
        # detection runs before the dialect is known: refuse a caller-owned
        # transaction before either touches the connection.
        if skip_ensure_catalog:
            owns_connection = dbapi_transaction_state(self.conn) is False
        else:
            self._require_idle_connection("MaterializedViewManager initialization")
            owns_connection = True

        if engine_version is not None:
            # A pinned version skips detection, not the probe of the connection's
            # statistical functions (they decide what the original view returns).
            _raw_conn = unwrap_dbapi_connection(self.conn)[0]
            self.engine_version: EngineVersion = with_probed_mysql_collation(
                _raw_conn,
                with_probed_sqlite_statistics(
                    _raw_conn, parse_engine_version(engine_version, default_dialect=hint_d)
                ),
            )
        else:
            self.engine_version = detect_engine_version(self.conn, hint_dialect=hint_d)

        self.dialect: Dialect = self.engine_version.dialect
        self.subdialect: EngineSubdialect = self.engine_version.subdialect
        self.ignore_limitations = ignore_limitations
        if isinstance(accept_limitations, str):
            accept_limitations = [accept_limitations]
        # Limitation codes accepted for every view this manager installs, in
        # addition to the codes stored with each view (see register_view).
        self.accept_limitations: Tuple[str, ...] = tuple(
            sorted({str(c).strip() for c in (accept_limitations or ()) if str(c).strip()})
        )
        # Diagnostic codes not emitted as warnings (still in plan.strategy_diagnostics).
        self.silence_diagnostics: Tuple[str, ...] = tuple(silence_diagnostics or ())
        self.object_prefix = normalize_object_prefix(object_prefix, self.dialect)
        self.strict = strict
        self.pg_fillfactor = pg_fillfactor
        self.sqlite_strict_backing = sqlite_strict_backing
        self.sqlite_without_rowid = sqlite_without_rowid
        self.catalog_table = (
            f"{self.object_prefix}catalog" if self.object_prefix else "matview_catalog"
        )
        # Engine-native binding (matview.binding): the stored column types of a
        # server view are the engine's own. The binder opens its own
        # connections (bind_connect, else ones with this connection's
        # parameters) and binds under the registration session's settings,
        # read while this connection is idle: at construction and at the start
        # of each operation that finds it idle (a read operation inside a
        # caller's transaction uses the last ones read).
        self._bind_connect: Optional[Callable[[], Any]] = bind_connect or binding.owned_connector(self.conn)
        self._bind_session: Optional[binding.RegistrationSession | binding.CannotBind] = None
        # A SQLite connection under a server dialect (an emulation, as the
        # transpiling test adapters are): no server to bind on, so the stored
        # types are the model's, as offline.
        self._emulated_server = self.dialect != Dialect.SQLITE and binding.driver_family(self.conn) == "sqlite"
        if owns_connection:
            self._capture_bind_session()

        if not skip_ensure_catalog:
            self._ensure_catalog()
        if owns_connection and dbapi_transaction_state(self.conn) is True:
            # Only reads (version detection) can be left open here.
            self._rollback()

    def _capture_bind_session(self) -> None:
        """Read the registration session's binding settings (the connection
        must be idle); SQLite views are typed by the Python model (no bind)."""
        if self.dialect == Dialect.SQLITE or self._emulated_server:
            return
        self._bind_session = _registration_bind_session(self.conn)

    def _require_idle_connection(self, operation: str) -> None:
        """Raise TransactionOwnershipError unless the manager can own the next transaction."""
        for layer in dbapi_connection_layers(self.conn):
            # sqlite3.LEGACY_TRANSACTION_CONTROL exists only on Python 3.12+.
            legacy_control = getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL", None)
            if isinstance(layer, sqlite3.Connection) and legacy_control is not None:
                mode = getattr(layer, "autocommit", legacy_control)
                if mode != legacy_control:
                    raise TransactionOwnershipError(
                        f"{operation} requires a sqlite3 connection with legacy transaction "
                        f"control (autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL, the default; "
                        f"isolation_level=None is supported); got autocommit={mode!r}"
                    )
        state = dbapi_transaction_state(self.conn)
        if state is True:
            raise TransactionOwnershipError(
                f"{operation} cannot run inside a caller-owned transaction: it executes "
                f"DDL and commits its own transaction, which would commit the caller's "
                f"uncommitted work (MySQL/MariaDB DDL commits it implicitly). Commit or "
                f"roll back the connection's transaction first."
            )
        if state is None:
            raise TransactionOwnershipError(
                f"{operation} cannot determine whether {type(self.conn).__module__}."
                f"{type(self.conn).__qualname__} has an open transaction, so it cannot "
                f"guarantee not to commit caller-owned work. Supported drivers report it "
                f"through in_transaction (sqlite3, apsw, mysql-connector), "
                f"get_transaction_status() (psycopg2) or server_status (PyMySQL). pg8000 and "
                f"mysqlclient (MySQLdb) do not report it: connect with psycopg2 (PostgreSQL) or "
                f"PyMySQL / mysql-connector-python (MySQL/MariaDB) instead."
            )

    @contextmanager
    def _owned_transaction(self, operation: str) -> Iterator[None]:
        """Own the connection's transaction for one top-level lifecycle operation.

        The connection must be idle. A PostgreSQL connection in autocommit mode
        is switched to explicit transactions for the duration (every DDL
        statement would otherwise commit separately, exposing half-installed
        views and the trigger-installation/population race) and restored
        afterwards. On success a still-open transaction is committed; on
        failure it is rolled back. Both are manager-owned by construction.
        """
        self._require_idle_connection(operation)
        self._capture_bind_session()
        restore_autocommit: List[Any] = []
        if self.dialect == Dialect.POSTGRES:
            # Only the physical driver connection: pool proxies (SQLAlchemy's
            # _ConnectionFairy) forward attribute reads to it, but an attribute
            # written on the proxy would shadow the driver's setting.
            physical = dbapi_connection_layers(self.conn)[-1]
            if getattr(physical, "autocommit", None) is True:
                physical.autocommit = False
                restore_autocommit.append(physical)
        self._lifecycle_depth = 1
        succeeded = False
        saved_search_path: Optional[str] = None
        try:
            saved_search_path = self._pg_pin_search_path()
            self._pg_caller_search_path = saved_search_path
            if self.dialect == Dialect.POSTGRES:
                # The pin is committed on its own: a rollback inside the
                # operation (a retried repair) would otherwise undo it, and the
                # operation's transaction can still choose its isolation level.
                self._commit()
            if operation in self._CATALOG_CHANGING_OPERATIONS:
                self._lock_catalog_for_change()
            yield
            succeeded = True
        finally:
            self._lifecycle_depth = 0
            try:
                if dbapi_transaction_state(self.conn) is not False:
                    if succeeded:
                        self._commit()
                        if dbapi_transaction_state(self.conn) is not False:
                            # Never report success for work that is not
                            # committed (e.g. a connection whose commit() is
                            # a no-op): undo it and fail.
                            self._rollback()
                            raise RuntimeError(
                                f"{operation}: committing did not end the transaction on "
                                f"{type(self.conn).__module__}.{type(self.conn).__qualname__}; "
                                f"the operation was rolled back"
                            )
                    else:
                        self._rollback()
            finally:
                try:
                    self._pg_caller_search_path = None
                    if saved_search_path is not None:
                        self._pg_restore_search_path(saved_search_path, operation, raise_on_failure=succeeded)
                finally:
                    for layer in restore_autocommit:
                        if dbapi_transaction_state(self.conn) is not False:
                            self._rollback()
                        layer.autocommit = True

    @contextmanager
    def _maintenance_session(self, plan: MaterializedViewPlan) -> Iterator[None]:
        """Fill the backing table as its triggers maintain it: in UTC for a ``utc_maintenance`` view, and under
        the session settings the view was registered with (``plan.session_pins``: a quotient or a GROUP_CONCAT
        follows the session that evaluates it), then give the session's own back."""
        settings: List[Tuple[str, Any]] = [("time_zone", "+00:00")] if plan.utc_maintenance else []
        settings += list(plan.session_pins)
        if not settings:
            yield
            return
        with self._cursor() as cur:
            previous = []
            for name, _ in settings:
                cur.execute(f"SELECT @@SESSION.{name}")
                previous.append((name, cur.fetchone()[0]))
            for name, value in settings:
                cur.execute(f"SET SESSION {name} = %s", (value,))
        try:
            yield
        except Exception as exc:
            if not self._is_group_concat_cut_error(exc):
                raise
            raise UnsupportedMaterializedViewError(
                f"View {plan.view_name!r}: a GROUP_CONCAT (or JSON_ARRAYAGG) result is longer than the "
                f"group_concat_max_len the view "
                f"was registered under, which the engine reports as error 1260 to the statements that fill or "
                f"maintain the view (a plain SELECT would return the cut text, which a stored result cannot "
                f"reproduce). Remedy: raise it in the registering session "
                f"(SET SESSION group_concat_max_len = <the longest result>) and register the view again: that "
                f"value is pinned in the maintenance triggers."
            ) from exc
        finally:
            with self._cursor() as cur:
                for name, value in reversed(previous):
                    cur.execute(f"SET SESSION {name} = %s", (value,))

    def _pg_pin_search_path(self) -> Optional[str]:
        """PostgreSQL: run a lifecycle operation, and record in every function it
        creates (``SET search_path FROM CURRENT``), the connection's effective
        schemas followed by ``pg_temp`` (`pg_pinned_search_path`). The setting
        is session-level, so it survives the operation's intermediate commits.
        Returns the value to restore, or None when nothing was changed."""
        if self.dialect != Dialect.POSTGRES:
            return None
        with self._cursor() as cur:
            cur.execute(
                "SELECT pg_catalog.current_setting('search_path'), "
                "pg_catalog.current_schemas(false)::pg_catalog.text[]"
            )
            row = cur.fetchone()
            if not row or not isinstance(row[1], (list, tuple)):
                return None
            schemas = [str(s) for s in row[1]]
            # Population, backfill, repair and every other statement of the operation run with the
            # schemas nobody else can create objects in, like the maintenance functions do: a function
            # planted in a creatable schema of the caller's path would otherwise fill the stored view.
            # The schema the objects are created in stays (registration refuses it while it is creatable).
            searched = [s for s in schemas if s != "pg_catalog"]
            # (An emulation over another engine has no roles to ask.)
            creatable = frozenset() if self._emulated_server else binding.postgres_creatable_schemas(self.conn, schemas)
            if searched and searched[0] not in creatable:
                schemas = [s for s in schemas if s not in creatable]
            pinned = pg_pinned_search_path(schemas)
            if pinned is None:
                return None
            self._execute_param(cur, bound_sql("SELECT pg_catalog.set_config('search_path', ", Slot.NEXT, ", false)"), (pinned,))
            if not self._emulated_server:
                self._execute_param(
                    cur, bound_sql("SELECT pg_catalog.set_config('matview.caller_search_path', ", Slot.NEXT, ", false)"), (str(row[0]),)
                )
        self._pg_pinned_search_path = pinned
        return str(row[0])

    def _pg_restore_search_path(self, value: str, operation: str, *, raise_on_failure: bool) -> None:
        """Give the connection back the ``search_path`` it had before
        ``operation`` pinned it. A failure is never silent: it raises when the
        operation succeeded, and warns when the operation's own error is already
        propagating (which it must not replace)."""
        failure: Optional[BaseException] = None
        for _attempt in range(2):
            try:
                if dbapi_transaction_state(self.conn) is not False:
                    self._rollback()  # a failed commit left it open
                with self._cursor() as cur:
                    self._execute_param(cur, bound_sql("SELECT pg_catalog.set_config('search_path', ", Slot.NEXT, ", false)"), (value,))
                    if not self._emulated_server:
                        cur.execute("SELECT pg_catalog.set_config('matview.caller_search_path', '', false)")
                self._commit()
                return
            except Exception as exc:  # A cancelled statement, a broken connection.
                failure = exc
                try:
                    self._rollback()
                except Exception:
                    pass
        message = (
            f"{operation}: could not restore this connection's search_path to {value!r} ({failure}); "
            f"the session keeps the path pinned for generated code. Run SET search_path = {value} or "
            f"close the connection."
        )
        if raise_on_failure:
            raise RuntimeError(message) from failure
        warnings.warn(message, RuntimeWarning, stacklevel=3)

    def _pg_with_source_schemas(self, schemas: Dict[str, TableSchema]) -> Dict[str, TableSchema]:
        """``schemas`` with the schema each table resolves in, so maintenance can
        read the sources schema-qualified."""
        names = [ts.name for ts in schemas.values()]
        if not names:
            return schemas
        found: Dict[str, str] = {}
        with self._cursor() as cur:
            self._execute_param(
                cur,
                bound_sql(
                    "SELECT v.t, n.nspname FROM (VALUES ",
                    *[part for i in range(len(names)) for part in (", (" if i else "(", Slot.NEXT, ")")],
                    ") AS v(t) "
                    "JOIN pg_catalog.pg_class c ON c.oid = pg_catalog.to_regclass(pg_catalog.quote_ident(v.t)) "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace",
                ),
                tuple(names),
            )
            for row in cur.fetchall() or []:
                if not str(row[1]).startswith("pg_temp"):
                    found[str(row[0])] = str(row[1])
        return {
            key: replace(ts, db_schema=found[ts.name]) if ts.name in found else ts
            for key, ts in schemas.items()
        }

    def _refuse_unresolvable_qualified_sources(self, plan: MaterializedViewPlan) -> None:
        """Maintenance reads each source by one name. A schema- or
        database-qualified source is supported only when the bare name is the
        same relation; otherwise another table would silently be maintained."""
        if self.dialect not in (Dialect.POSTGRES, Dialect.MYSQL):
            return
        try:
            ast = parse_sql_ast(plan.view_spec.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return
        refs = {
            (str(t.db), str(t.name), sqlglot_exp.Table(this=t.this.copy(), db=t.args["db"].copy()).sql(
                dialect="postgres" if self.dialect == Dialect.POSTGRES else "mysql"
            ), t.this.copy())
            for t in ast.find_all(sqlglot_exp.Table)
            if t.db and t.name
        }
        for db, name, qualified, ident in sorted(refs, key=lambda r: r[2]):
            with self._cursor() as cur:
                if self.dialect == Dialect.POSTGRES:
                    self._execute_param(
                        cur,
                        bound_sql(
                            "SELECT pg_catalog.to_regclass(", Slot.NEXT, ") IS DISTINCT FROM pg_catalog.to_regclass(", Slot.NEXT, ")"
                        ),
                        (qualified, ident.sql(dialect="postgres")),
                    )
                    row = cur.fetchone()
                    if row and row[0] is True:
                        raise UnsupportedMaterializedViewError(
                            f"View '{plan.view_name}' reads {qualified}, but maintenance reads sources by "
                            f"name and {ident.sql(dialect='postgres')} is a different relation (or none) under "
                            f"this connection's search_path. Register with a search_path in which the bare name "
                            f"resolves to {qualified}: list schema {db} before any other schema that has a table "
                            f"of that name (SET search_path = ..., {db}, ...)."
                        )
                else:
                    cur.execute("SELECT DATABASE()")
                    row = cur.fetchone()
                    if row and isinstance(row[0], str) and row[0] != db:
                        raise UnsupportedMaterializedViewError(
                            f"View '{plan.view_name}' reads {qualified}, a table of another database: only "
                            f"tables of the connected database ({row[0]}) are maintained. Connect to database "
                            f"{db}, or move the table."
                        )

    def _refuse_mysql_temporary_shadows(self, tables: Sequence[str]) -> None:
        """MySQL/MariaDB: this session's ``TEMPORARY`` table replaces a base table
        of the same name in every statement the manager runs, qualified or not."""
        if self.dialect != Dialect.MYSQL:
            return
        for table in sorted({str(t) for t in tables}):
            with self._cursor() as cur:
                try:
                    cur.execute("SHOW CREATE TABLE `" + table.replace("`", "``") + "`")
                    row = cur.fetchone()
                except Exception:
                    continue  # No such table: compilation reports it.
            if row and len(row) > 1 and mysql_creates_temporary_table(str(row[1])):
                raise UnsupportedMaterializedViewError(
                    f"This session has a TEMPORARY table `{table}`, which replaces the base table of that "
                    f"name in every statement of the session: matview would read the temporary one. Run "
                    f"DROP TEMPORARY TABLE `{table}`, or use another connection."
                )

    # Lifecycle operations that add, replace, drop or repopulate views. On
    # PostgreSQL they take the catalog lock bulk_changes() holds, so they wait
    # for an open bulk_changes() block (and it for them) instead of
    # interleaving with it.
    _CATALOG_CHANGING_OPERATIONS = frozenset(
        {"register_view", "sync_views", "drop_view", "apply_schema_ddl", "repair_view"}
    )

    def _lock_catalog_for_change(self) -> None:
        """PostgreSQL: SHARE ROW EXCLUSIVE on the catalog until the transaction ends.

        Self-conflicting and conflicting with every catalog write, but not with
        the reads writer triggers make, so writers are never blocked by it.
        No-op on other engines (SQLite serializes writers; MySQL/MariaDB uses
        a locking catalog read in bulk_changes()) and when no catalog exists.

        Called on an idle connection it opens the lifecycle transaction, and
        pins it to READ COMMITTED first: lifecycle transactions populate
        stores after their trigger DDL has locked the base tables, which is
        exact only if the populating statement takes a fresh snapshot. On a
        REPEATABLE READ or SERIALIZABLE session the snapshot would be fixed by
        the transaction's first query (this catalog probe), before those
        locks, and writes committed in between would be neither read by the
        population nor applied by a trigger. Transactions that need a
        snapshot (incremental backfill) set their own isolation level.
        """
        if self.dialect != Dialect.POSTGRES:
            return
        with self._cursor() as cur:
            if dbapi_transaction_state(self.conn) is False:
                cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SELECT to_regclass(%s)", (self.catalog_table,))
            row = cur.fetchone()
            if row and row[0] is not None:
                cur.execute(f"LOCK TABLE {self.catalog_table} IN SHARE ROW EXCLUSIVE MODE")

    # The statement every SQLite connection that writes a source table must run;
    # configure_sqlite_connection() executes and verifies it. It is the only
    # session setup the generated SQLite triggers rely on.
    SQLITE_WRITER_PRAGMA = "PRAGMA recursive_triggers = ON;"

    @staticmethod
    def configure_sqlite_connection(connection: Any) -> Any:
        """Enable and verify the SQLite settings maintenance triggers rely on.

        Call this on every SQLite connection that can write the base tables of
        a materialized view (for example from a connection-pool hook) and
        returns ``connection``. ``PRAGMA recursive_triggers`` is per
        connection, and only when it is ON on the connection executing an
        ``INSERT OR REPLACE`` / ``REPLACE`` does SQLite fire DELETE triggers for
        the rows the conflict resolution removes; otherwise the materialized
        view keeps the replaced rows. The manager configures its own
        connection, which does not configure any other. Raises RuntimeError
        when the setting does not take effect; idempotent.
        """
        if not callable(getattr(connection, "cursor", None)):
            raise TypeError("connection must provide a DB-API cursor() method")
        cursor = connection.cursor()
        try:
            cursor.execute(MaterializedViewManager.SQLITE_WRITER_PRAGMA)
            cursor.execute("PRAGMA recursive_triggers;")
            row = cursor.fetchone()
            if row is None or int(row[0]) != 1:
                raise RuntimeError(
                    "SQLite PRAGMA recursive_triggers could not be enabled on this connection; "
                    "INSERT OR REPLACE / REPLACE through it would bypass materialized-view "
                    "DELETE maintenance"
                )
        finally:
            close = getattr(cursor, "close", None)
            if callable(close):
                close()
        return connection

    def _ensure_catalog(self) -> None:
        if self.dialect == Dialect.SQLITE:
            # Fail closed: a manager connection whose REPLACE statements skip
            # DELETE maintenance must not be used.
            self.configure_sqlite_connection(self.conn)
        with self._cursor() as cur:
            if self.dialect == Dialect.MYSQL:
                try:
                    cur.execute("SET SESSION collation_connection = @@collation_database;")
                except Exception:
                    pass
            # Probe the catalog table with a plain read before issuing DDL:
            # on MySQL/MariaDB, CREATE TABLE IF NOT EXISTS requests an exclusive
            # metadata lock (MDL_EXCLUSIVE) even when the table already exists,
            # which stalls behind any active writer whose trigger watermark read
            # holds MDL_SHARED_READ on the catalog table.
            # MySQL/MariaDB only: on PostgreSQL the probe would resolve the catalog through
            # search_path, while CREATE TABLE places a missing one in the first schema of it.
            catalog_exists = False
            if self.dialect == Dialect.MYSQL:
                try:
                    cur.execute(f"SELECT 1 FROM {self.catalog_table} WHERE 1 = 0")
                    cur.fetchall()
                    self._commit()
                    catalog_exists = True
                except Exception:
                    self._rollback()
            if not catalog_exists:
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.catalog_table} (
                        view_name VARCHAR(255) NOT NULL PRIMARY KEY,
                        view_sql TEXT NOT NULL,
                        strategy VARCHAR(64) NOT NULL,
                        signature_hash VARCHAR(64) NOT NULL,
                        backing_table VARCHAR(255) NOT NULL,
                        aux_tables_json TEXT NOT NULL,
                        trigger_names_json TEXT NOT NULL,
                        function_names_json TEXT NOT NULL,
                        trigger_ddls_json TEXT NOT NULL,
                        backfill_cursor_pk BIGINT DEFAULT NULL,
                        backfill_max_pk BIGINT DEFAULT NULL,
                        backfill_active INTEGER NOT NULL DEFAULT 0,
                        backfill_owner VARCHAR(64) DEFAULT NULL,
                        accepted_limitations_json TEXT DEFAULT NULL,
                        partitions_json TEXT DEFAULT NULL,
                        session_pins_json TEXT DEFAULT NULL
                    ){" ENGINE=InnoDB" if self.dialect == Dialect.MYSQL else ""};
                    """
                )
                self._commit()
            # A catalog from another version of the generator (missing a column) would make every
            # catalog read fail and look like "no catalog": fail loudly instead.
            try:
                cur.execute(f"SELECT {', '.join(self._CATALOG_COLUMNS)} FROM {self.catalog_table} WHERE 1 = 0")
                cur.fetchall()
                self._commit()
            except Exception as exc:
                self._rollback()
                raise RuntimeError(
                    f"the materialized-view catalog {self.catalog_table} does not have the expected columns "
                    f"({', '.join(self._CATALOG_COLUMNS)}): it was created by another version of matview. "
                    f"Drop the catalog and the materialized views it lists (the project does not migrate "
                    f"catalogs) and register the views again. Cause: {exc}"
                ) from exc

    _CATALOG_COLUMNS: Tuple[str, ...] = (
        "view_name", "view_sql", "strategy", "signature_hash", "backing_table", "aux_tables_json",
        "trigger_names_json", "function_names_json", "trigger_ddls_json", "backfill_cursor_pk",
        "backfill_max_pk", "backfill_active", "backfill_owner", "accepted_limitations_json", "partitions_json",
        "session_pins_json",
    )

    def _commit(self) -> None:
        if hasattr(self.conn, "commit"):
            self.conn.commit()
        elif dbapi_transaction_state(self.conn) is True:
            # Connections without DB-API commit() (raw apsw.Connection) are
            # committed with the SQL statement.
            with self._cursor() as cur:
                cur.execute("COMMIT;")

    def _rollback(self) -> None:
        if hasattr(self.conn, "rollback"):
            try:
                self.conn.rollback()
            except Exception:
                pass
        elif dbapi_transaction_state(self.conn) is True:
            try:
                with self._cursor() as cur:
                    cur.execute("ROLLBACK;")
            except Exception:
                pass

    def _execute_param(self, cur: Any, statement: BoundSQL, params: Sequence[Any]) -> Any:
        # Asked of the connection, as cursors may be proxied.
        packages = {
            klass.__module__.partition(".")[0]
            for layer in dbapi_connection_layers(self.conn)
            for klass in type(layer).__mro__
        }
        escape_percent: Optional[bool] = None
        # mysql-connector and MariaDB Connector/Python send ``%%`` as written. A
        # ``%s`` in user text makes the former raise, never bind the wrong value.
        if packages & {"mysql", "mariadb"}:
            escape_percent = False
        elif packages & {"psycopg2", "psycopg", "pymysql", "MySQLdb"}:
            escape_percent = True
        return statement.execute(cur, self.dialect, params, escape_percent=escape_percent)

    @staticmethod
    def _savepoint_create(cur: Any, name: str) -> None:
        cur.execute(f"SAVEPOINT {name};")

    @staticmethod
    def _savepoint_release(cur: Any, name: str) -> None:
        cur.execute(f"RELEASE SAVEPOINT {name};")

    @staticmethod
    def _savepoint_rollback_and_release(cur: Any, name: str) -> None:
        cur.execute(f"ROLLBACK TO SAVEPOINT {name};")
        cur.execute(f"RELEASE SAVEPOINT {name};")

    def close(self) -> None:
        """Close any connection and dispose any SQLAlchemy engine owned by this manager."""
        owned_engine = getattr(self, "_owned_sa_engine", None)
        if getattr(self, "_owns_raw_conn", False):
            close_fn = getattr(self.conn, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        if owned_engine is not None:
            try:
                owned_engine.dispose()
            except Exception:
                pass
            self._owned_sa_engine = None

    def view_reference(self, catalog_name: str) -> str:
        """The user-facing name that resolves to exactly the view registered as
        ``catalog_name`` (PostgreSQL: quoted, because an unquoted name folds)."""
        if self.dialect != Dialect.POSTGRES:
            return catalog_name
        return '"' + catalog_name.replace('"', '""') + '"'

    def _resolve_user_view_name(self, name: str, catalog: Dict[str, Dict[str, Any]]) -> str:
        """Catalog name of a view the USER names (drop, repair, diagnostics, CLI).

        PostgreSQL reads a name the way the server does: ``"MixedView"`` (quoted)
        is exactly that spelling, while an unquoted ``MixedView`` is
        ``mixedview``. An unquoted name no view is registered under by its folded
        spelling still matches a view registered with exactly that spelling (the
        catalog spelling a listing shows). Other engines: exact."""
        if self.dialect != Dialect.POSTGRES:
            return self._resolve_catalog_name(name, catalog)
        if len(name) >= 2 and name[0] == name[-1] == '"':
            return self._resolve_catalog_name(name[1:-1].replace('""', '"'), catalog)
        folded = self._resolve_catalog_name(ascii_fold(name), catalog)
        return folded if folded in catalog else self._resolve_catalog_name(name, catalog)

    def _resolve_catalog_name(self, name: str, catalog: Dict[str, Dict[str, Any]]) -> str:
        if name in catalog:
            return name
        if self.object_prefix:
            prefixed = (
                name
                if name.startswith(self.object_prefix)
                else f"{self.object_prefix}{name}"
            )
            if prefixed in catalog:
                return prefixed
            if name.startswith(self.object_prefix):
                unprefixed = name[len(self.object_prefix) :]
                if unprefixed in catalog:
                    return unprefixed
        conn = getattr(self, "conn", None)
        if self.dialect == Dialect.POSTGRES and conn is not None:
            trunc = binding.pg_canonicalize_identifier(conn, name)
            if trunc != name and trunc in catalog:
                return trunc
        return name

    @_manager_read_operation
    def fetch_schema(self, extra_schema_sql: Optional[str] = None) -> Dict[str, TableSchema]:
        """Fetches the live schema of all user base tables from the connected database."""
        schemas = introspect_database_schemas(
            self.conn,
            dialect=self.dialect,
            object_prefix=self.object_prefix,
        )
        schemas.pop(self.catalog_table, None)
        if extra_schema_sql:
            for name, declared in parse_table_schema(extra_schema_sql, dialect=self.dialect).items():
                live = schemas.get(name)
                # The DDL text does not carry the live table's CREATE INDEX statements
                # (it declares only its UNIQUE constraints): the live indexes are the
                # table's, plus any declared index the live table does not have yet.
                if live is not None and live.indexes:
                    live_keys = {(ix.columns, ix.unique) for ix in live.indexes}
                    extra = tuple(ix for ix in declared.indexes if (ix.columns, ix.unique) not in live_keys)
                    declared = replace(declared, indexes=(*live.indexes, *extra))
                schemas[name] = declared
        return schemas

    def _fetch_plain_views(
        self,
        extra_schema_sql: Optional[str] = None,
        exclude_views: Sequence[str] = (),
    ) -> Tuple[Dict[str, str], Optional[str]]:
        """Fetches live plain (non-materialized) SQL views, merged with any in `extra_schema_sql`."""
        plain_views, current_schema = introspect_plain_views(
            self.conn,
            dialect=self.dialect,
            object_prefix=self.object_prefix,
            exclude_views=exclude_views,
        )
        if extra_schema_sql:
            excl_low = {str(v).lower() for v in exclude_views if v}
            for pv_name, pv_sql in parse_plain_views(extra_schema_sql, dialect=self.dialect).items():
                if pv_name.lower() not in excl_low:
                    plain_views[pv_name] = pv_sql
        return plain_views, current_schema

    @_manager_owned_operation("apply_schema_ddl")
    def apply_schema_ddl(self, ddl_sql: str, auto_sync_views: bool = True) -> None:
        """
        Safely executes schema DDL changes (e.g. `CREATE TABLE`, `ALTER TABLE`) and
        automatically refreshes any registered materialized views whose underlying
        base table schema changed.

        Refused before anything runs (``UnsafeReplacementError``, nothing executed): on
        MySQL/MariaDB, with ``auto_sync_views=True``, DDL that touches a base table of a
        registered, complete view (such a view cannot be replaced atomically; the error
        names the views). Supported recipe: ``drop_view()`` each named view, apply the
        DDL, then ``register_view()`` them again.

        Reported after the DDL ran (``DriftAfterDdlError``; the DDL is committed and is
        not undone, so do not run it again): registered views that are still drifted
        once the DDL is applied, including views the DDL did not touch. Every drifted
        view whose definition is unchanged is repaired (``repair_view()``) and every one
        is attempted, so a failing repair does not stop the others. The error names each
        view that stays drifted and the statement that repairs it: a failed repair, a
        view with an unfinished backfill (left as registered) and, on MySQL/MariaDB, a
        complete view (``drop_view()`` then ``register_view()``).
        """
        statements = [
            stmt
            for stmt in _split_top_level(_strip_sql_comments(ddl_sql, dialect=self.dialect), ";", dialect=self.dialect)
            if stmt.strip()
        ]
        if auto_sync_views and self.dialect == Dialect.MYSQL:
            affected = self._views_affected_by_ddl(statements)
            if affected:
                raise UnsafeReplacementError(
                    f"Refusing to apply schema DDL on {self.subdialect.value}: it changes base "
                    f"tables of the registered materialized view(s) {', '.join(affected)}, which "
                    f"would then have to be replaced, and MySQL/MariaDB DDL commits implicitly so "
                    f"they cannot be replaced atomically. Nothing was executed. Supported recipe: "
                    f"drop_view() each of these views, apply the DDL, then register_view() them "
                    f"again (readers see them disappear and fill)."
                )
        # What the script does to the tables the registered views read is asked of the catalog, in
        # the script's own transaction (see _table_fingerprints); a view over a table the script
        # rewrote, replaced a column of, or otherwise changed is marked there, so that the mark
        # survives a failed or interrupted repair and sync_views rebuilds the view.
        tables_by_view = self._tables_by_view() if self.dialect == Dialect.POSTGRES else {}
        watched = sorted({spec for specs in tables_by_view.values() for spec in specs})
        with self._cursor() as cur:
            before = self._table_fingerprints(cur, watched)
            first_transaction = self._transaction_id(cur) if watched else None
            caller_path = self._pg_caller_search_path
            try:
                if caller_path is not None:
                    # The caller's DDL resolves and creates objects under the
                    # caller's own search_path (a schema it creates first included);
                    # only generated code runs with the pinned one.
                    self._execute_param(cur, bound_sql("SELECT pg_catalog.set_config('search_path', ", Slot.NEXT, ", true)"), (caller_path,))
                for stmt in statements:
                    cur.execute(stmt)
                if caller_path is not None:
                    # Whatever the script set (SET search_path, set_config, RESET),
                    # views are synchronized under the pinned path again.
                    self._execute_param(
                        cur, bound_sql("SELECT pg_catalog.set_config('search_path', ", Slot.NEXT, ", false)"), (self._pg_pinned_search_path,)
                    )
                if watched and self._transaction_id(cur) != first_transaction:
                    # The script ended our transaction (COMMIT, ROLLBACK, COMMIT AND CHAIN, ..) and may have
                    # left another one open: what it left is its own work, committed like the rest.
                    self._commit()
            except Exception:
                # What a script committed before it failed stays committed: the views over it are marked
                # (in a new transaction) before the error is raised. Nothing changed if it committed nothing.
                if watched:
                    self._rollback()
                    self._mark_views_over_changed_relations(cur, tables_by_view, watched, before)
                raise
            self._mark_views_over_changed_relations(cur, tables_by_view, watched, before)
        if auto_sync_views:
            self._synchronize_views_after_ddl()

    def _mark_views_over_changed_relations(
        self, cur: Any, tables_by_view: Mapping[str, Sequence[str]], watched: Sequence[str], before: Mapping[str, Optional[str]]
    ) -> None:
        """Mark the views reading a relation that no longer looks as it did in ``before`` (a script ran in
        between) with the sentinel signature, and commit."""
        marked = _views_over_changed_relations(tables_by_view, before, self._table_fingerprints(cur, watched))
        if marked:
            self._lock_catalog_for_change()
            for view_name in marked:
                self._execute_param(
                    cur,
                    bound_sql(f"UPDATE {self.catalog_table} SET signature_hash = ", Slot.NEXT, " WHERE view_name = ", Slot.NEXT),
                    (_REWRITTEN_IN_PLACE_SIGNATURE, view_name),
                )
        self._commit()

    def _tables_by_view(self) -> Dict[str, List[str]]:
        """PostgreSQL: for every registered view, the source tables recorded when it was installed (the
        keys of its partition snapshot: quoted, qualified names; their partitions are found by the
        fingerprint). A view without a usable snapshot reads none: the drift check reports it."""
        return {
            name: sorted(entry["partitions"])
            for name, entry in self.get_catalog().items()
            if entry.get("partitions")
        }

    def _table_fingerprints(self, cur: Any, specs: Sequence[str]) -> Dict[str, Optional[str]]:
        """A digest per relation (a quoted, qualified name) of what the catalog says about it and its
        partitions and inheritance children: oid, name, kind, ``relfilenode`` (new after any rewrite of
        the table: ``ALTER COLUMN .. TYPE .. USING`` of the same type, VACUUM FULL, CLUSTER, TRUNCATE,
        whatever statement, function or DO block did it) and every column slot, dropped ones included
        (a dropped and re-added column is a new slot; types, nullability and the rest are in the
        signature). None when no such relation exists. One query for all relations. Taken before and
        after a script: the difference is what the script did."""
        if not specs:
            return {}
        self._execute_param(cur, bound_sql(_TABLE_FINGERPRINTS_SQL_HEAD, Slot.NEXT, _TABLE_FINGERPRINTS_SQL_TAIL), (list(specs),))
        found = {str(spec): str(digest) for spec, digest in cur.fetchall()}
        return {spec: found.get(spec) for spec in specs}

    def _transaction_id(self, cur: Any) -> int:
        """The id of the current top-level transaction (assigned if it had none)."""
        cur.execute("SELECT pg_catalog.txid_current()")
        return int(cur.fetchone()[0])

    def _synchronize_views_after_ddl(self) -> None:
        """Bring every registered view up to the schema the (already committed) DDL left, then repair what
        the DDL broke without changing a definition, or say precisely what remains.

        ``sync_views`` leaves a view whose definition is unchanged but whose maintenance is broken (a table
        dropped and recreated or swapped by renames: its triggers are gone or on the old table) reported;
        each such view is repaired on its own, every one is attempted, and the ones that stay drifted are
        reported together in one ``DriftAfterDdlError``. Not repaired, and reported: a view with an
        unfinished backfill (it is left as the caller registered it, e.g. with ``populate=False``) and, on
        MySQL/MariaDB, a complete view (its replacement cannot be atomic: ``UnsafeReplacementError``).
        """
        catalog = self.get_catalog()
        if not catalog:
            return
        try:
            status = self.sync_views([entry["view_sql"] for entry in catalog.values()])
        except UnsafeReplacementError as exc:
            # MySQL/MariaDB: a view the DDL did not touch is drifted by an earlier out-of-band change.
            raise DriftAfterDdlError(
                f"The schema DDL was applied and committed, but a registered view could not be brought up to "
                f"date: {exc} Do not run the DDL again."
            ) from exc
        # Close what sync_views left open: a failed repair is rolled back alone.
        self._commit()
        remaining: Dict[str, str] = {}
        first_failure: Optional[Exception] = None
        for view_name, view_status in status.items():
            if view_status in self._SYNC_OUTCOMES:
                continue
            refusal = self._ddl_repair_refusal(catalog[view_name])
            if refusal is not None:
                remaining[view_name] = f"{view_status}; {refusal}"
                continue
            try:
                self._lock_catalog_for_change()
                self.repair_view(view_name)
                self._commit()
            except Exception as exc:  # every other view is still repaired; all are reported below
                self._rollback()
                first_failure = first_failure or exc
                remaining[view_name] = (
                    f"{view_status}; its repair failed ({type(exc).__name__}: {exc}); fix the cause, then "
                    f"call repair_view({view_name!r})"
                )
        if remaining:
            raise DriftAfterDdlError(
                f"The schema DDL was applied and committed (do not run it again), but "
                f"{len(remaining)} registered view(s) are still drifted, so writes to their source tables "
                f"are not maintained exactly: "
                + "; ".join(f"{name!r}: {why}" for name, why in remaining.items())
                + "."
            ) from first_failure

    def _ddl_repair_refusal(self, entry: Dict[str, Any]) -> Optional[str]:
        """Why ``apply_schema_ddl`` does not repair the drifted view ``entry`` (and what does), or None."""
        name = entry["view_name"]
        if self._is_backfill_incomplete(entry):
            return (
                f"its backfill is unfinished and is left as registered; run repair_view({name!r}) to "
                f"populate and rebuild it"
            )
        if self.dialect == Dialect.MYSQL:
            return (
                f"MySQL/MariaDB cannot rebuild a complete view in place (UnsafeReplacementError); run "
                f"drop_view({name!r}) and then register_view() with its definition"
            )
        return None

    def _views_affected_by_ddl(self, statements: Sequence[str]) -> List[str]:
        """Registered complete views a DDL script could force to be replaced.

        A view is affected when the script mentions one of its base tables
        (the signature covers every column of every referenced table). A
        statement that cannot be parsed affects every view (fail closed).
        Views with an incomplete backfill are excluded: they may be rebuilt.
        """
        catalog = self.get_catalog()
        published = {n: e for n, e in catalog.items() if not self._is_backfill_incomplete(e)}
        if not published:
            return []
        touched: Set[str] = set()
        for stmt in statements:
            try:
                parsed = sqlglot.parse(stmt, read="mysql")
            except Exception:
                return sorted(published)
            tables = [t for tree in parsed if tree is not None for t in tree.find_all(sqlglot_exp.Table)]
            if not tables:
                return sorted(published)
            touched.update(t.name.lower() for t in tables if t.name)
        plain_views, cur_schema = self._fetch_plain_views(exclude_views=list(catalog.keys()))
        affected = []
        for name, entry in published.items():
            try:
                specs = parse_view_definitions(
                    entry["view_sql"],
                    dialect=self.dialect,
                    plain_views=plain_views,
                    current_schema=cur_schema,
                )
                referenced = {_strip_outer_ident_quotes(r).lower() for s in specs for r in s.referenced_tables}
                referenced.update(pv_name.lower() for s in specs for pv_name, _ in s.referenced_plain_views)
            except Exception:
                affected.append(name)
                continue
            if referenced & touched:
                affected.append(name)
        return sorted(affected)

    def _catalog_select(
        self, cur: Any, sql: str, errors: Optional[List[BaseException]] = None
    ) -> Optional[List[Any]]:
        """Run one catalog read; None if it failed (e.g. no catalog yet; the
        exception is appended to ``errors`` when given).

        Never ends a transaction it does not own: inside an open transaction
        the read runs under a savepoint that is rolled back to on failure
        (PostgreSQL aborts the whole transaction on a failed statement). Only
        when the connection was idle is the failed read's own transaction
        rolled back. With unknown transaction state the error propagates.
        """
        state = dbapi_transaction_state(self.conn)
        if state is True:
            self._savepoint_create(cur, "__matview_catalog_read")
            try:
                cur.execute(sql)
                rows = cur.fetchall()
            except Exception as exc:
                if errors is not None:
                    errors.append(exc)
                self._savepoint_rollback_and_release(cur, "__matview_catalog_read")
                return None
            self._savepoint_release(cur, "__matview_catalog_read")
            return rows
        try:
            cur.execute(sql)
            return cur.fetchall()
        except Exception as exc:
            if state is None:
                raise
            if errors is not None:
                errors.append(exc)
            self._rollback()
            return None

    @_manager_read_operation
    def get_catalog(self) -> Dict[str, Dict[str, Any]]:
        return self._read_catalog()

    def _read_catalog(self, lock_clause: str = "", required: bool = False) -> Dict[str, Dict[str, Any]]:
        """Read the catalog; ``lock_clause`` (e.g. MySQL ``LOCK IN SHARE MODE``)
        makes it a locking read, which does not open a consistent snapshot.
        With ``required`` an unreadable catalog raises instead of reading as
        empty (callers that suspend maintenance must know every view)."""
        with self._cursor() as cur:
            # One statement reads every catalog column this method needs (the catalog is
            # created with all of them: there are no catalogs from older versions).
            rows = self._catalog_select(
                cur,
                f"SELECT view_name, view_sql, strategy, signature_hash, backing_table, "
                f"aux_tables_json, trigger_names_json, function_names_json, trigger_ddls_json, "
                f"backfill_cursor_pk, backfill_max_pk, backfill_active, "
                f"accepted_limitations_json, partitions_json, session_pins_json "
                f"FROM {self.catalog_table}{lock_clause}",
            )
            if rows is None:
                if required:
                    raise RuntimeError(
                        f"the materialized-view catalog {self.catalog_table} could not be read"
                    )
                return {}
        accepted_rows = [(r[0], r[12]) for r in rows]
        partition_rows = [(r[0], r[13]) for r in rows]
        accepted_by_view: Dict[str, Any] = {}
        for arow in accepted_rows or ():
            try:
                accepted_by_view[arow[0]] = None if arow[1] is None else json.loads(arow[1])
            except (TypeError, ValueError):
                accepted_by_view[arow[0]] = {"definition": None, "codes": []}
        partitions_by_view: Dict[str, Any] = {}
        partitions_malformed_by_view: Dict[str, bool] = {}
        for prow in partition_rows or ():
            if prow[1] is None:
                partitions_by_view[prow[0]] = None
                partitions_malformed_by_view[prow[0]] = False
                continue
            try:
                parsed_parts = json.loads(prow[1])
                if self.dialect == Dialect.MYSQL:
                    valid_parts = (
                        isinstance(parsed_parts, dict)
                        and isinstance(parsed_parts.get("tables"), dict)
                        and all(
                            isinstance(tk, str)
                            and isinstance(tv, dict)
                            and isinstance(tv.get("partitions"), list)
                            and (tv.get("innodb") is None or isinstance(tv.get("innodb"), list))
                            for tk, tv in parsed_parts["tables"].items()
                        )
                    )
                else:
                    valid_parts = isinstance(parsed_parts, dict) and all(
                        isinstance(k, str)
                        and isinstance(v, list)
                        and all(
                            isinstance(item, list)
                            and len(item) == 3
                            and all(isinstance(elem, str) for elem in item)
                            for item in v
                        )
                        for k, v in parsed_parts.items()
                    )
                if not valid_parts:
                    partitions_by_view[prow[0]] = None
                    partitions_malformed_by_view[prow[0]] = True
                else:
                    partitions_by_view[prow[0]] = parsed_parts
                    partitions_malformed_by_view[prow[0]] = False
            except (TypeError, ValueError):
                partitions_by_view[prow[0]] = None
                partitions_malformed_by_view[prow[0]] = True
        out: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            out[row[0]] = {
                "view_name": row[0],
                "view_sql": row[1],
                "strategy": row[2],
                "signature_hash": row[3],
                "backing_table": row[4],
                "aux_tables": json.loads(row[5]),
                "trigger_names": json.loads(row[6]),
                "function_names": json.loads(row[7]),
                "trigger_ddls": json.loads(row[8]),
                "backfill_cursor_pk": row[9],
                "backfill_max_pk": row[10],
                "backfill_active": int(row[11]) if row[11] is not None else 0,
            }
            # Limitation codes overridden when the view was installed, bound
            # to the definition they were accepted for. A record that does not
            # match the stored definition (or is malformed) accepts nothing,
            # so recompiling the view refuses instead of carrying an
            # acceptance over to another definition.
            rec = accepted_by_view.get(row[0])
            codes: List[str] = []
            mismatch = False
            if rec is not None:
                if (
                    isinstance(rec, dict)
                    and isinstance(rec.get("codes"), list)
                    and rec.get("definition")
                    == _definition_digest(_stored_select_sql(row[1]), dialect=self.dialect)
                ):
                    codes = [str(c) for c in rec["codes"]]
                else:
                    mismatch = True
            out[row[0]]["accepted_limitations"] = codes
            out[row[0]]["accepted_definition"] = rec.get("definition") if isinstance(rec, dict) else None
            out[row[0]]["accepted_limitations_mismatch"] = mismatch
            out[row[0]]["session_pins"], out[row[0]]["strict_dml"] = _parse_session_pins(row[14])
            out[row[0]]["partitions"] = partitions_by_view.get(row[0])
            out[row[0]]["partitions_malformed"] = partitions_malformed_by_view.get(row[0], False)
        return out

    def _compute_signature(self, plan: MaterializedViewPlan, schemas: Dict[str, TableSchema]) -> str:
        h = hashlib.sha256()
        # The generated maintenance shape is part of the signature: a view
        # installed by an older generator (different backing columns, e.g. the
        # SQLite exact-SUM bookkeeping columns, or a bumped generator version
        # for trigger-only changes) is then rebuilt by register_view/sync_views
        # and repair_view instead of being kept with stale triggers.
        h.update(f"generator:{MATVIEW_GENERATOR_VERSION}".encode("utf-8"))
        h.update(f"strategy:{plan.strategy.value}".encode("utf-8"))
        h.update(f"backing:{plan.backing_table_ddl}".encode("utf-8"))
        h.update(f"reader:{plan.reader_view_ddl}".encode("utf-8"))
        h.update(_strip_sql_comments(plan.view_spec.raw_select_sql, dialect=self.dialect).encode("utf-8"))
        for pv_name, pv_def in sorted(plan.view_spec.referenced_plain_views, key=lambda kv: kv[0].lower()):
            h.update(f"pv:{pv_name.lower()}:{pv_def}".encode("utf-8"))
        # The tables the engine reports the view reads (through views too):
        # a redefined nested view or a dropped/added dependency is drift.
        # Partitions are not: a partition tree change is reported on its own.
        for schema, name, kind in plan.view_spec.engine_tables:
            if kind != "partition":
                h.update(f"dep:{schema}.{name}:{kind}".encode("utf-8"))
        if self.dialect == Dialect.POSTGRES:
            # Catalog state a view's result depends on that changes without a
            # trigger firing: enum labels, called functions, stored generation expressions.
            tables = [(s, n) for s, n, kind in plan.view_spec.engine_tables if kind != "partition"]
            for line in binding.result_evidence(self.conn, "postgres", tables, plan.view_spec.engine_functions):
                h.update(f"ev:{line}".encode("utf-8"))
        h.update(f"prefix:{plan.object_prefix}".encode("utf-8"))
        for idx_ddl in plan.index_ddls:
            h.update(f"idx:{idx_ddl}".encode("utf-8"))
        low_map = {k.lower(): v for k, v in schemas.items()}
        for ref_t in sorted(plan.view_spec.referenced_tables, key=str.lower):
            ts = low_map.get(ref_t.lower())
            if ts:
                for c_name, c_def in sorted(ts.columns.items()):
                    vgen_sig = f":vgen:{c_def.generation_expr or ''}" if c_def.generated_virtual else ""
                    nd_sig = ":nondet:1" if c_def.nondeterministic_collation else ""
                    # A declared collation is part of what the maintenance triggers compare with (a column
                    # converted to another collation raises 1267 in them); some introspection paths carry it
                    # only here, not inside ``data_type``.
                    coll_sig = f":coll:{c_def.collation}" if c_def.collation else ""
                    # ``SELECT *`` gains or loses a column when one is made visible or invisible.
                    coll_sig += ":invisible" if c_def.invisible else ""
                    h.update(
                        f"{ts.name}.{c_name}:{c_def.data_type}:{c_def.not_null}:{c_def.primary_key}{vgen_sig}{nd_sig}{coll_sig}".encode("utf-8")
                    )
                if ts.fk_cascade_actions:
                    h.update(
                        f"{ts.name}:fk:{','.join(sorted(set(ts.fk_cascade_actions)))}".encode("utf-8")
                    )
                if ts.fk_cascade_edges:
                    edge_sig = ";".join(f"{t}:{','.join(acts)}" for t, acts in ts.fk_cascade_edges)
                    h.update(f"{ts.name}:fk_edges:{edge_sig}".encode("utf-8"))
                if (
                    self.dialect == Dialect.MYSQL
                    and self.subdialect == EngineSubdialect.MARIADB
                    and not ts.effective_pk_columns()
                ):
                    if ts.has_foreign_keys:
                        h.update(f"{ts.name}:mariadb_has_fk".encode("utf-8"))
                    if ts.is_partitioned:
                        h.update(f"{ts.name}:mariadb_partitioned".encode("utf-8"))
                    uq_sigs = sorted(
                        ",".join(c.lower() for c in idx.columns)
                        for idx in ts.indexes
                        if idx.unique and not idx.where_clause and idx.columns
                    )
                    if uq_sigs:
                        h.update(f"{ts.name}:mariadb_uqs:{';'.join(uq_sigs)}".encode("utf-8"))
                if self.dialect == Dialect.SQLITE:
                    # The SQLite writer-probe guard fires only for the columns
                    # that can make UPDATE OR REPLACE delete another row
                    # (`_sqlite_unique_key_columns`): a new or dropped unique
                    # index changes which columns those are.
                    uq_sigs = sorted(
                        f"{','.join(idx.columns)}/{idx.where_clause or ''}" for idx in ts.indexes if idx.unique
                    )
                    if uq_sigs:
                        h.update(f"{ts.name}:sqlite_uqs:{';'.join(uq_sigs)}".encode("utf-8"))
                if ts.without_rowid:
                    h.update(f"{ts.name}:without_rowid".encode("utf-8"))
                if ts.strict:
                    h.update(f"{ts.name}:strict".encode("utf-8"))
        if self.dialect == Dialect.SQLITE:
            # The SQLite planner couples join sources over cascading FK paths
            # through any table of the schema (_sqlite_fk_cascade_coupling), so
            # the cascading edges of every table reachable from a source along
            # such edges are part of the plan: adding or dropping a cascading
            # FK on an intermediate table off the view changes the closure.
            ref_low = {t.lower() for t in plan.view_spec.referenced_tables}
            for ts in self._fk_cascade_closure(low_map, ref_low):
                if ts.name.lower() in ref_low:
                    continue  # hashed above
                edge_sig = ";".join(f"{t}:{','.join(acts)}" for t, acts in ts.fk_cascade_edges)
                h.update(f"fk_closure:{ts.name}:{edge_sig}:{','.join(sorted(set(ts.fk_cascade_actions)))}".encode("utf-8"))
        return h.hexdigest()

    @staticmethod
    def _fk_cascade_closure(low_map: Dict[str, TableSchema], roots: Set[str]) -> List[TableSchema]:
        """Tables (sorted by lower-cased name) reachable from ``roots`` along
        cascading FK edges (parent to child), plus every table with cascading
        actions toward an unrecorded parent (which may be any table)."""
        children_of: Dict[str, Set[str]] = {}
        unknown: Set[str] = set()
        for t_low, ts in low_map.items():
            for parent_low, _acts in ts.fk_cascade_edges:
                if parent_low:
                    children_of.setdefault(parent_low, set()).add(t_low)
                else:
                    unknown.add(t_low)
            if ts.fk_cascade_actions and not ts.fk_cascade_edges:
                unknown.add(t_low)
        seen: Set[str] = set(roots) | unknown
        stack = sorted(seen)
        while stack:
            cur = stack.pop()
            for child in children_of.get(cur, ()):
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        return [low_map[t] for t in sorted(seen) if t in low_map]

    @staticmethod
    def _serialize_view_sql_with_indexes(plan: MaterializedViewPlan) -> str:
        q_vname = quote_sql_identifier(plan.logical_view_name, plan.dialect, allow_qualified=False)
        src_select = plan.view_spec.original_select_sql or plan.view_spec.raw_select_sql
        exposed_low = {c.lower() for c in plan.user_columns if c} | {
            it.alias.lower() for it in plan.view_spec.select_items if it.alias
        }
        parts = [f"CREATE VIEW {q_vname} AS {src_select.strip().rstrip(';')};"]
        for idx_spec in plan.user_indexes:
            u_kw = "UNIQUE " if idx_spec.unique else ""
            n_str = f"{quote_sql_identifier(idx_spec.name, plan.dialect, allow_qualified=False)} " if idx_spec.name else ""
            using_str = f" USING {idx_spec.using_method}" if idx_spec.using_method else ""
            w_str = f" WHERE {idx_spec.where_clause}" if idx_spec.where_clause else ""
            ser_cols = [
                quote_sql_identifier(c, plan.dialect, allow_qualified=False)
                if c.strip().lower() in exposed_low
                else c
                for c in idx_spec.columns
            ]
            parts.append(
                f"CREATE {u_kw}INDEX {n_str}ON {q_vname}{using_str} "
                f"({', '.join(ser_cols)}){w_str};"
            )
        return "\n".join(parts)

    @_manager_read_operation
    def planned_drop(self, view_name: str) -> Optional[List[DropObject]]:
        """The objects ``drop_view(view_name)`` would drop, in execution order.

        Changes nothing. Returns None when ``view_name`` (logical or prefixed
        name) is not registered. Raises RuntimeError when the catalog cannot be
        read and UnsafeDropError when ``drop_view()`` would refuse.
        """
        catalog = self._read_catalog(required=True)
        resolved_name = self._resolve_user_view_name(view_name, catalog)
        entry = catalog.get(resolved_name)
        if entry is None:
            return None
        with self._cursor() as cur:
            return self._drop_plan(cur, resolved_name, entry, catalog, check_dependents=True)

    @_manager_owned_operation("drop_view")
    def drop_view(
        self, view_name: str, expected_objects: Optional[Sequence[DropObject]] = None
    ) -> bool:
        """Drop a registered materialized view: exactly the objects its catalog entry records.

        Drops the application-facing view itself (its name stops resolving;
        no plain view is left in its place), its maintenance triggers and
        functions, its backing and auxiliary tables and its catalog entry
        (see ``planned_drop()``), each resolved and qualified in the schema
        holding the catalog. Base tables, their data and every other object
        are left untouched. Returns False, changing nothing, when ``view_name``
        is not registered. Raises RuntimeError, changing nothing, when the
        catalog cannot be read, and UnsafeDropError, changing nothing, when
        another object reads the view or uses its objects, when a definition
        that might cannot be inspected, when a recorded object is shared with
        another registered view or has an unexpected kind, or when
        ``expected_objects`` (a ``planned_drop()`` result the caller reviewed)
        differs from what would be dropped.

        SQLite and PostgreSQL drop everything in one transaction. MySQL and
        MariaDB commit each DROP: drops are serialized by a named lock, the
        view is dropped first and the catalog entry last, so a failure
        part-way leaves the view unreadable but still registered, and calling
        ``drop_view()`` again finishes the drop.
        """
        return self._drop_view(view_name, check_dependents=True, expected_objects=expected_objects)

    def _drop_view(
        self,
        view_name: str,
        check_dependents: bool,
        expected_objects: Optional[Sequence[DropObject]] = None,
    ) -> bool:
        with self._cursor() as cur:
            # SQLite: take the single writer lock; MySQL/MariaDB: the drop lock
            # (DDL there commits, so no transaction can hold the catalog row).
            # Either way the catalog entry is read, and the plan verified,
            # only once no other drop can run.
            self._reserve_sqlite_writer(cur)
            locked = self._acquire_drop_lock(cur)
            try:
                catalog = self._read_catalog(required=True)
                resolved_name = self._resolve_user_view_name(view_name, catalog)
                entry = catalog.get(resolved_name)
                if entry is None:
                    return False
                steps = self._drop_plan(cur, resolved_name, entry, catalog, check_dependents=check_dependents)
                if expected_objects is not None and [tuple(s) for s in expected_objects] != [
                    tuple(s) for s in steps
                ]:
                    raise UnsafeDropError(
                        f"Refusing to drop materialized view '{resolved_name}': the objects to drop "
                        f"changed since they were reviewed. Nothing was changed."
                    )
                self._execute_drop_steps(cur, resolved_name, steps)
                self._commit()
                return True
            finally:
                if locked:
                    self._release_drop_lock(cur)

    # Lock names are limited to 64 characters: database and catalog names are
    # cut to fit (a collision only makes two drops wait for each other). No
    # hash function: not every supported server has the same ones.
    _MYSQL_DROP_LOCK = bound_sql("CONCAT('__matview_drop:', LEFT(CONCAT(DATABASE(), '.', ", Slot.NEXT, "), 48))")

    def _acquire_drop_lock(self, cur: Any) -> bool:
        """MySQL/MariaDB: take the per-catalog drop lock (session-level, so it survives DDL commits)."""
        if self.dialect != Dialect.MYSQL:
            return False
        self._execute_param(
            cur,
            bound_sql("SELECT GET_LOCK(", self._MYSQL_DROP_LOCK, ", @@SESSION.lock_wait_timeout)"),
            (self.catalog_table,),
        )
        row = cur.fetchone()
        if not row or row[0] != 1:
            raise RuntimeError(
                "another drop of a materialized view in this database holds the drop lock; "
                "nothing was changed, retry later"
            )
        return True

    def _release_drop_lock(self, cur: Any) -> None:
        self._execute_param(cur, bound_sql("DO RELEASE_LOCK(", self._MYSQL_DROP_LOCK, ")"), (self.catalog_table,))

    @staticmethod
    def _recorded_object_names(view_name: str, entry: Dict[str, Any], rules: view_drop.NameRules) -> Set[str]:
        """The objects a catalog entry records, as the engine itself compares their names."""
        names = {view_name, entry["backing_table"], *entry["aux_tables"], *entry["trigger_names"]}
        names.update(str(fn).split("(", 1)[0] for fn in entry["function_names"])
        return {rules.stored(str(n)) for n in names if n}

    def _drop_plan(
        self,
        cur: Any,
        resolved_name: str,
        entry: Dict[str, Any],
        catalog: Dict[str, Dict[str, Any]],
        check_dependents: bool,
    ) -> List[DropObject]:
        """Every statement dropping one registered generation, in execution order.

        Raises UnsafeDropError if the drop could drop or break objects the
        view does not own (dependent objects only with ``check_dependents``).
        """
        schema = view_drop.registered_schema(cur, self._execute_param, self.dialect, self.catalog_table)
        if self.dialect == Dialect.SQLITE:
            rules = view_drop.NameRules(Dialect.SQLITE)
        elif self.dialect == Dialect.MYSQL:
            rules = view_drop.NameRules(Dialect.MYSQL, view_drop.mysql_names_case_sensitive(cur))
        else:
            rules = view_drop.NameRules(Dialect.POSTGRES)
        # From here on, the names the engine actually gave the objects (the
        # generated DDL leaves simple identifiers unquoted, which PostgreSQL
        # folds to lower case); the catalog key is kept for the catalog row.
        view = view_drop.created_name(resolved_name, self.dialect)
        entry = view_drop.effective_entry(entry, self.dialect)
        catalog = {
            view_drop.created_name(k, self.dialect): view_drop.effective_entry(e, self.dialect)
            for k, e in catalog.items()
        }
        # Shared objects: the same object under the engine's own name
        # resolution (PostgreSQL: exact; SQLite: case-insensitive; MySQL/MariaDB:
        # per lower_case_table_names), never merely similar-looking names.
        own = self._recorded_object_names(view, entry, rules)
        for other_name, other in catalog.items():
            if other_name == view:
                continue
            shared = own & self._recorded_object_names(other_name, other, rules)
            if shared:
                raise UnsafeDropError(
                    f"Refusing to drop materialized view '{resolved_name}': the catalog records "
                    f"{', '.join(sorted(shared))} for registered view '{other_name}' as well, so "
                    f"dropping it would break that view. Nothing was changed."
                )
        if self.dialect == Dialect.SQLITE:
            plan = view_drop.plan_sqlite(cur, view, entry, rules)
        elif self.dialect == Dialect.MYSQL:
            plan = view_drop.plan_mysql(cur, self._execute_param, schema, view, entry, rules)
        else:
            plan = view_drop.plan_postgres(cur, self._execute_param, schema, view, entry)
        if check_dependents:
            if self.dialect == Dialect.SQLITE:
                dependents = view_drop.dependents_sqlite(cur, plan, catalog, rules)
            elif self.dialect == Dialect.MYSQL:
                dependents = view_drop.dependents_mysql(cur, schema, plan, catalog, rules)
            else:
                dependents = view_drop.dependents_postgres(
                    cur, self._execute_param, schema, plan, catalog, self.catalog_table, rules
                )
            if dependents:
                raise UnsafeDropError(
                    f"Refusing to drop materialized view '{resolved_name}': "
                    f"{'; '.join(dependents)} may read it or use its objects and would stop working. "
                    f"Drop or redefine them first. Nothing was changed."
                )
        return [*plan.steps, DropObject("catalog entry", resolved_name, "")]

    def _execute_drop_steps(self, cur: Any, resolved_name: str, steps: Sequence[DropObject]) -> None:
        for step in steps:
            if step.kind != "catalog entry":
                try:
                    cur.execute(step.sql)
                except Exception as exc:
                    sqlstate = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
                    if self.dialect == Dialect.POSTGRES and sqlstate == "2BP01":
                        # dependent_objects_still_exist: the transaction rolls back.
                        raise UnsafeDropError(
                            f"Refusing to drop materialized view '{resolved_name}': PostgreSQL reports "
                            f"objects that depend on {step.name}: {exc}. Nothing was changed."
                        ) from exc
                    raise
                continue
            if self.dialect == Dialect.SQLITE and self.engine_version.supports_sqlite_returning:
                self._execute_param(
                    cur,
                    bound_sql(
                        f"DELETE FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT, " RETURNING view_name;"
                    ),
                    (resolved_name,),
                )
                try:
                    cur.fetchall()
                except Exception:
                    pass
            else:
                self._execute_param(
                    cur,
                    bound_sql(
                        f"DELETE FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT, ";"
                    ),
                    (resolved_name,),
                )

    def _reserve_sqlite_writer(self, cur: Any) -> None:
        """On SQLite, open the manager-owned write transaction (BEGIN IMMEDIATE).

        sqlite3 does not open a transaction for DDL, so without this every
        CREATE/DROP commits on its own. BEGIN IMMEDIATE also takes the
        database's single writer lock up front, so no independent writer can
        commit between the statements that follow.
        """
        if self.dialect == Dialect.SQLITE and dbapi_transaction_state(self.conn) is not True:
            cur.execute("BEGIN IMMEDIATE;")

    def _drop_registered_objects(self, cur: Any, resolved_name: str, entry: Dict[str, Any]) -> None:
        """Drop one registered generation (objects and catalog row) without committing."""
        steps = self._drop_plan(cur, resolved_name, entry, {resolved_name: entry}, check_dependents=False)
        self._execute_drop_steps(cur, resolved_name, steps)

    def _replacement_refusal(
        self, view_name: str, existing: Dict[str, Any], populate: bool, incremental_backfill: bool
    ) -> Optional[UnsafeReplacementError]:
        """Why replacing ``existing`` cannot keep the published view until the new one is ready.

        A view whose pk-range backfill is incomplete publishes nothing correct,
        so it may always be rebuilt (the documented recovery).
        """
        if self._is_backfill_incomplete(existing):
            return None
        if self.dialect == Dialect.MYSQL:
            reason = (
                "MySQL/MariaDB DDL commits implicitly, so the old generation cannot be kept "
                "until the replacement is built and populated"
            )
        elif populate and incremental_backfill:
            reason = (
                "an incremental backfill commits batch by batch, so readers would see a "
                "partially populated replacement"
            )
        else:
            return None
        return UnsafeReplacementError(
            f"Refusing to replace materialized view '{view_name}' on {self.subdialect.value}: "
            f"{reason}. The published view and its catalog entry are unchanged. To replace "
            f"it non-atomically (readers see the view disappear and then fill), call "
            f"drop_view() and then register_view()."
        )

    @_manager_owned_operation("backfill_incrementally")
    def backfill_incrementally(
        self,
        plan: MaterializedViewPlan,
        batch_size: int = 500,
        on_progress: Optional[Callable[[int, int], None]] = None,
        snapshot_isolation: bool = False,
    ) -> int:
        """
        Incrementally backfills the materialized view in bounded chunks of `batch_size`
        (by PK/rowid range folding for algebraic views, group-key batches for distinct/holistic
        views, or limit/offset batches for general views), coordinating the active cursor
        watermark (`backfill_cursor_pk`, `backfill_max_pk`, `backfill_active`) in
        `__matview_catalog` and optionally running under `snapshot_isolation=True`.
        Returns the total number of batches executed.

        Fail-closed contract for pk-range backfills: the watermark is claimed
        atomically, so at most one session folds a view. If a non-snapshot run
        stops after committing its claim, the original exception propagates
        (annotated) and the watermark stays active at the last committed
        chunk, so triggers keep excluding the unfolded range. Any later call
        for that view -- or for a view whose pk-range backfill already
        completed, or while another session's backfill is running -- raises
        `BackfillInterruptedError` before folding anything, in either
        isolation mode, and leaves the watermark untouched. There is no
        automatic resume; rebuild with ``register_view(..., force_rebuild=True)``
        or ``drop_view()`` + ``register_view()``.
        """
        if not snapshot_isolation and batch_size > 0:
            sub_list = plan.sub_plans if plan.sub_plans else [plan]
            for p in sub_list:
                if p.incremental_backfill_spec is not None:
                    if (
                        p.incremental_backfill_spec.mode != "pk_range_fold"
                        or not p.has_watermark_triggers
                    ):
                        raise UnsupportedMaterializedViewError(
                            f"Incremental backfill without snapshot isolation requires watermark-gated triggers and pk_range_fold mode; view '{p.view_name}' does not meet these requirements."
                        )

        if plan.sub_plans:
            # Each sub-plan refuses (before folding anything) if its watermark
            # is claimed or completed, so re-running a partially completed
            # multi-view plan fails closed on the first finished sub-plan
            # instead of re-folding it.
            total_b = 0
            for sp in plan.sub_plans:
                total_b += self.backfill_incrementally(
                    sp,
                    batch_size=batch_size,
                    on_progress=on_progress,
                    snapshot_isolation=snapshot_isolation,
                )
            return total_b

        # MySQL/MariaDB snapshot mode is a locked repopulation (see below).
        # The probes are built first: their metadata reads end the read
        # transaction they open.
        mysql_lock_stmts = (
            self._mysql_lock_probe_stmts(plan)
            if snapshot_isolation and self.dialect == Dialect.MYSQL
            else []
        )
        cur = self.conn.cursor()
        snapshot_started = False
        self._backfill_watermark_claimed = False
        self._backfill_owner_token = None
        self._backfill_committed_watermark: Optional[Tuple[int, int]] = None
        try:
            if snapshot_isolation:
                try:
                    if self.dialect == Dialect.POSTGRES:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
                    elif self.dialect == Dialect.MYSQL:
                        if dbapi_transaction_state(self.conn) is True:
                            self._rollback()
                        # Exactness comes from the lock probes below (every
                        # writer committed before them or waits for this
                        # transaction) and from emptying the store; starting
                        # the consistent snapshot only at the first plain read,
                        # after the probes, is defence in depth.
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
                        cur.execute("START TRANSACTION;")
                    elif self.dialect == Dialect.SQLITE:
                        self._savepoint_create(cur, "__mv_backfill_snap")
                    else:
                        raise RuntimeError(
                            f"Snapshot isolation is not implemented for {self.dialect.value}"
                        )
                except Exception as exc:
                    self._rollback()
                    raise RuntimeError(
                        f"Unable to establish snapshot isolation for {self.dialect.value} backfill"
                    ) from exc
                snapshot_started = True
                if self.dialect == Dialect.POSTGRES:
                    # Acquire catalog ROW EXCLUSIVE -> base_t SHARE BEFORE the
                    # first query freezes the REPEATABLE READ snapshot: preserves
                    # global catalog -> base_t lock order with register/drop/repair,
                    # waits for in-flight writers, and blocks new writers until
                    # this snapshot backfill commits (backfill_active = 0).
                    cur.execute(f"LOCK TABLE {self.catalog_table} IN ROW EXCLUSIVE MODE;")
                    pg_lock_targets = _postgres_base_table_lock_targets(
                        plan, object_prefix=self.object_prefix
                    )
                    if pg_lock_targets:
                        cur.execute(
                            f"LOCK TABLE {', '.join(pg_lock_targets)} IN SHARE MODE;"
                        )
                elif self.dialect == Dialect.MYSQL:
                    # MySQL/MariaDB DDL commits, so the maintenance triggers
                    # existed (and maintained the store from every write
                    # committed since) before this transaction. A snapshot
                    # backfill on top of that store double-counts or resurrects
                    # those writes. Instead: shared next-key locks on every
                    # base table first (each writer, also an in-flight one,
                    # commits before or waits until this transaction commits,
                    # as in repair_view), then the snapshot and an emptied
                    # store, which the backfill fills from scratch.
                    self._run_lock_probes(cur, mysql_lock_stmts)

            # Fail closed before folding anything: a claimed or completed
            # watermark means another backfill is running, an earlier one was
            # interrupted, or the view is already populated; folding again
            # would double-count.
            # A MySQL/MariaDB snapshot backfill empties the store next, so it
            # reads the watermark with a locking read: a concurrent claim
            # (another snapshot backfill, uncommitted) is waited for and then
            # seen, instead of clearing that backfill's rows (which MariaDB's
            # snapshot isolation reports as 1020). A locking read takes no
            # consistent snapshot.
            self._refuse_unless_backfill_unclaimed(
                self._catalog_entry(
                    cur, plan.view_name,
                    for_update=snapshot_isolation and self.dialect == Dialect.MYSQL,
                ),
                plan.view_name,
            )
            if snapshot_isolation and self.dialect == Dialect.MYSQL:
                # Unclaimed: the store holds only what triggers applied since
                # they were created, all of which the backfill re-reads.
                self._clear_view_contents(cur, plan)
            if snapshot_isolation and self.dialect == Dialect.SQLITE:
                # Upgrade the savepoint to a RESERVED write lock before reading
                # base tables so no concurrent writer can interleave.
                self._execute_param(
                    cur,
                    bound_sql(
                        f"UPDATE {self.catalog_table} SET backfill_active = backfill_active "
                        "WHERE view_name = ", Slot.NEXT, " AND backfill_cursor_pk IS NULL"
                    ),
                    (plan.view_name,),
                )

            with self._maintenance_session(plan):
                return self._backfill_incrementally_with_cursor(
                    plan, batch_size, on_progress, snapshot_isolation, cur
                )
        except BaseException as failure:
            # A refusal (pre-check, lost claim, fence) means this call owns no
            # watermark: only roll back. Resetting would wait for the row lock
            # held by the owning backfill (defeating fail-fast) and has nothing
            # of ours to reset.
            refused = isinstance(failure, BackfillInterruptedError)
            if snapshot_isolation:
                if snapshot_started:
                    self._rollback_snapshot_backfill(cur, None if refused else plan.view_name)
            else:
                self._rollback()
                if (
                    self.dialect == Dialect.SQLITE
                    and not hasattr(self.conn, "rollback")
                    and getattr(self.conn, "in_transaction", False)
                ):
                    try:
                        cur.execute("ROLLBACK;")
                    except Exception:
                        pass
                if refused:
                    pass
                elif not self._backfill_watermark_claimed:
                    self._best_effort_reset_backfill_watermark(plan.view_name)
                else:
                    # Fail closed: this call committed an active pk-range
                    # watermark (and possibly folded chunks). Keep it so
                    # triggers keep excluding the unfolded range; refuse to
                    # resume (see BackfillInterruptedError).
                    # The original exception type is preserved for callers;
                    # the note states the resulting state and the repair.
                    # No database access here: it could replace the original
                    # exception (e.g. a lost connection) or leave a read
                    # transaction open. Use the last watermark this call
                    # committed, tracked in memory.
                    exc_now = sys.exc_info()[1]
                    if exc_now is not None and hasattr(exc_now, "add_note"):
                        cursor_pk, max_pk = self._backfill_committed_watermark or (None, None)
                        try:
                            if cursor_pk is not None and cursor_pk == max_pk:
                                # The last batch committed (max, max, active=0)
                                # together with its fold (e.g. on_progress
                                # raised after the final batch).
                                exc_now.add_note(
                                    f"matview: incremental backfill of '{plan.view_name}' had already "
                                    f"completed (watermark cursor_pk={cursor_pk}, max_pk={max_pk} "
                                    f"recorded as complete) when this error was raised; the view is "
                                    f"fully populated."
                                )
                            else:
                                exc_now.add_note(
                                    f"matview: incremental backfill of '{plan.view_name}' stopped after "
                                    f"committing progress; its watermark is kept active (last committed "
                                    f"cursor_pk={cursor_pk}, max_pk={max_pk}) and the view is incomplete. "
                                    f"It is not resumed: {_REPAIR_GUIDANCE}"
                                )
                        except Exception:
                            pass
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def _rollback_snapshot_backfill(self, cur: Any, view_name: Optional[str] = None) -> None:
        """Roll back a failed snapshot backfill without leaving its transaction open."""
        if self.dialect == Dialect.SQLITE:
            try:
                self._savepoint_rollback_and_release(cur, "__mv_backfill_snap")
                return
            except Exception:
                # If the savepoint no longer exists or the connection is already
                # in an error state, a full rollback is the safest recovery.
                self._rollback()
                if view_name:
                    self._best_effort_reset_backfill_watermark(view_name)
                return
        self._rollback()
        if view_name:
            self._best_effort_reset_backfill_watermark(view_name)

    def _catalog_entry(self, cur: Any, view_name: str, for_update: bool = False) -> Optional[Dict[str, Any]]:
        self._execute_param(
            cur,
            bound_sql(
                f"SELECT backfill_cursor_pk, backfill_max_pk, backfill_active "
                f"FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT, " FOR UPDATE" if for_update else "",
            ),
            (view_name,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "backfill_cursor_pk": row[0],
            "backfill_max_pk": row[1],
            "backfill_active": int(row[2]) if row[2] is not None else 0,
        }

    @staticmethod
    def _is_backfill_incomplete(entry: Dict[str, Any]) -> bool:
        return entry.get("backfill_active") == 1

    @staticmethod
    def _refuse_unless_backfill_unclaimed(entry: Optional[Dict[str, Any]], view_name: str) -> None:
        if not entry or entry.get("backfill_cursor_pk") is None:
            return
        if entry.get("backfill_active") == 1:
            reason = (
                "its pk-range backfill is either still RUNNING in another session or was "
                "INTERRUPTED (the catalog cannot tell these apart); the view is incomplete. If one "
                "is running, wait for it to finish. A repair or rebuild takes the watermark over, so "
                "a running backfill stops at its next batch without folding more"
            )
        else:
            reason = "the view was already populated; backfilling again would double-count"
        raise BackfillInterruptedError(
            view_name, reason, entry.get("backfill_cursor_pk"), entry.get("backfill_max_pk")
        )

    # Watermark value recorded as "completed" when there was nothing to fold
    # (empty base table) or after repair_view(). For pk-range views any
    # non-NULL cursor with backfill_active = 0 means "populated"; triggers only
    # gate on backfill_active = 1, so the number itself never gates rows.
    _COMPLETED_MARKER_PK = 0

    def _is_snapshot_row_changed_error(self, exc: BaseException) -> bool:
        """MariaDB innodb_snapshot_isolation: the row changed since the snapshot."""
        if self.dialect != Dialect.MYSQL:
            return False
        code = getattr(exc, "errno", None)
        if code is None and getattr(exc, "args", None):
            code = exc.args[0]
        return code == 1020

    def _is_group_concat_cut_error(self, exc: BaseException) -> bool:
        """MySQL/MariaDB 1260: a GROUP_CONCAT result longer than ``group_concat_max_len`` stops a DML statement
        in strict mode, where the live view's plain SELECT returns the cut text."""
        if self.dialect != Dialect.MYSQL:
            return False
        code = getattr(exc, "errno", None)
        if code is None and getattr(exc, "args", None):
            code = exc.args[0]
        return code == 1260

    def _is_concurrent_group_insert_error(self, exc: BaseException) -> bool:
        """PostgreSQL MERGE has no upsert semantics: when a writer's trigger
        concurrently creates the backing row of a group the chunk is about to
        INSERT, the chunk fails with unique_violation (23505). The whole batch
        rolled back, so re-running it (now taking the MATCHED path) is exact."""
        if self.dialect != Dialect.POSTGRES:
            return False
        return (getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)) == "23505"

    def _is_lock_timeout_error(self, exc: BaseException) -> bool:
        """PostgreSQL lock_timeout (55P03); MySQL 1205 is already transient."""
        if self.dialect == Dialect.POSTGRES:
            return (getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)) == "55P03"
        return False

    def _claim_backfill_watermark(
        self, cur: Any, view_name: str, cursor_pk: int, max_pk: int, active: int = 1,
        retry: bool = True,
        on_retry_begin: Optional[Callable[[], None]] = None,
    ) -> None:
        """Atomically claim the pk-range watermark: only one backfill may own it.

        A conditional UPDATE (only while backfill_cursor_pk IS NULL) re-checks
        the latest committed row after any concurrent claimer commits, so two
        sessions cannot both fold the view. It waits for the catalog row lock
        instead of using NOWAIT: on MySQL/MariaDB every open writer
        transaction holds a shared lock on that row (the triggers' watermark
        subquery), so a NOWAIT conflict cannot be told apart from another
        claim. Consequently a second claimer of a *snapshot* backfill waits for
        the first one's transaction (or the engine lock timeout) and is then
        refused. Deadlock victims and lock-wait timeouts are retried with the
        batch backoff; exhausting them is reported as such.

        The claim also records a fresh random ownership token
        (backfill_owner), which every end-of-batch compare-and-set checks.
        (cursor, max) alone is not an identity: after a takeover (rebuild,
        drop + register) a new backfill can reach the very same (cursor, max)
        while the old one is paused, and the old one would then keep folding
        its stale chunk SQL into the new store (ABA).
        """
        token = uuid.uuid4().hex
        attempt = 0
        while True:
            try:
                self._execute_param(
                    cur,
                    bound_sql(
                        f"UPDATE {self.catalog_table} "
                        "SET backfill_cursor_pk = ", Slot.NEXT, ", backfill_max_pk = ", Slot.NEXT, ", backfill_active = ", Slot.NEXT, ", "
                        "backfill_owner = ", Slot.NEXT, " "
                        "WHERE view_name = ", Slot.NEXT, " AND backfill_cursor_pk IS NULL"
                    ),
                    (cursor_pk, max_pk, active, token, view_name),
                )
                break
            except Exception as exc:
                if self._is_snapshot_row_changed_error(exc):
                    self._rollback()
                    raise BackfillInterruptedError(
                        view_name, f"a concurrent session claimed the pk-range backfill watermark ({exc!r})"
                    ) from exc
                if not (self._is_transient_lock_error(exc) or self._is_lock_timeout_error(exc)):
                    raise
                self._rollback()
                # A snapshot claim cannot be retried: the rollback ended the snapshot.
                if not retry or attempt >= self._BACKFILL_TRANSIENT_RETRIES:
                    raise BackfillInterruptedError(
                        view_name,
                        f"could not lock the catalog row to claim the backfill within the engine "
                        f"lock timeout after {attempt + 1} attempts (held by long-running writer "
                        f"transactions or another backfill): {exc!r}",
                    ) from exc
                attempt += 1
                self._backfill_sleep(self._backfill_retry_delay(attempt))
                if on_retry_begin is not None:
                    on_retry_begin()
        claimed = getattr(cur, "rowcount", None)
        if claimed is None or claimed < 0:
            # Driver/adapter without a DML rowcount (all supported DB-API
            # drivers report one): verify the claim by re-reading the row.
            self._execute_param(
                cur,
                bound_sql(
                    f"SELECT backfill_cursor_pk, backfill_max_pk, backfill_active, backfill_owner "
                    f"FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT
                ),
                (view_name,),
            )
            row = cur.fetchone()
            claimed = 1 if row and (row[0], row[1], int(row[2] or 0), row[3]) == (
                cursor_pk, max_pk, active, token
            ) else 0
        if claimed != 1:
            self._rollback()
            raise BackfillInterruptedError(
                view_name, "another session claimed the pk-range backfill watermark first"
            )
        self._backfill_owner_token = token

    def _advance_backfill_watermark(
        self, cur: Any, view_name: str, cursor_pk: int, upper_pk: int, max_pk: int, active: int
    ) -> None:
        """Advance the watermark at the end of a batch, only if this backfill
        still owns it (compare-and-set on the cursor it committed).

        The exclusive catalog row lock is taken here, after the chunk's range
        lock and fold -- the same lock order as before ownership checks
        existed -- so writers are not blocked for the whole batch. A
        PostgreSQL non-snapshot batch already holds it (_run_pk_range_batch).
        upper_pk > cursor_pk, so a matching row is always changed (MySQL
        reports changed, not matched, rows). Engine deadlock/lock-wait-timeout
        errors propagate to the batch retry, which is exact because the
        watermark only advances together with the fold. Zero rows means
        repair_view/rebuild/drop took the view over: roll the fold back, stop.
        The ownership token from the claim is part of the comparison, so a
        newer backfill that happens to sit at the same (cursor, max) is never
        mistaken for this one.
        """
        token = self._backfill_owner_token
        if token is None:
            raise RuntimeError("internal error: pk-range batch without a claimed ownership token")
        try:
            self._execute_param(
                cur,
                bound_sql(
                    f"UPDATE {self.catalog_table} "
                    "SET backfill_cursor_pk = ", Slot.NEXT, ", backfill_max_pk = ", Slot.NEXT, ", backfill_active = ", Slot.NEXT, " "
                    "WHERE view_name = ", Slot.NEXT, " AND backfill_cursor_pk = ", Slot.NEXT, " AND backfill_max_pk = ", Slot.NEXT, " "
                    "AND backfill_active = 1 AND backfill_owner = ", Slot.NEXT
                ),
                (upper_pk, max_pk, active, view_name, cursor_pk, max_pk, token),
            )
        except Exception as exc:
            if self._is_snapshot_row_changed_error(exc):
                self._rollback()
                raise BackfillInterruptedError(
                    view_name,
                    "the backfill watermark was taken over (repair_view, rebuild or drop) while this "
                    "backfill was running; its in-flight batch was rolled back and it stopped",
                    cursor_pk,
                    max_pk,
                ) from exc
            raise
        owned = getattr(cur, "rowcount", None)
        if owned is None or owned < 0:
            self._execute_param(
                cur,
                bound_sql(
                    f"SELECT backfill_cursor_pk, backfill_max_pk, backfill_active, backfill_owner "
                    f"FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT
                ),
                (view_name,),
            )
            row = cur.fetchone()
            owned = 1 if row and (row[0], row[1], int(row[2] or 0), row[3]) == (
                upper_pk, max_pk, active, token
            ) else 0
        if owned != 1:
            self._rollback()
            raise BackfillInterruptedError(
                view_name,
                "the backfill watermark was taken over (repair_view, rebuild or drop) while this "
                "backfill was running; its in-flight batch was rolled back and it stopped",
                cursor_pk, max_pk,
            )

    def _best_effort_reset_backfill_watermark(self, view_name: str) -> None:
        # Unclaimed views stay fail-closed at (NULL, NULL, backfill_active=1) so
        # triggers remain gated and check_schema_drift() continues to report
        # backfill_incomplete until a backfill claims and completes them (or
        # repair_view() / force_rebuild takes over). Claimed views likewise stay
        # fail-closed at their last committed watermark.
        _ = view_name
        return None

    # Bounded retries for a non-snapshot pk-range batch chosen as a deadlock /
    # serialization victim by the engine while independent writers run.
    _BACKFILL_TRANSIENT_RETRIES = 20
    # Bounded exponential backoff with jitter between those retries. Retrying
    # immediately re-collides with the same still-running writer transactions;
    # waiting lets them commit or be replayed. Sleep and RNG are injectable
    # (instance attributes) so tests are fast and exact.
    _BACKFILL_RETRY_BASE_DELAY_S = 0.01
    _BACKFILL_RETRY_MAX_DELAY_S = 0.25
    _backfill_sleep = staticmethod(time.sleep)
    _backfill_rng: Any = random.Random()
    _backfill_watermark_claimed = False
    _backfill_owner_token: Optional[str] = None
    accept_limitations: Tuple[str, ...] = ()
    ignore_limitations: bool = False

    def _backfill_retry_delay(self, attempt: int) -> float:
        """Delay before retry number `attempt` (1-based): jitter in [d/2, d],
        d = min(max, base * 2**(attempt-1))."""
        ceiling = min(
            self._BACKFILL_RETRY_MAX_DELAY_S,
            self._BACKFILL_RETRY_BASE_DELAY_S * (2 ** (attempt - 1)),
        )
        return ceiling * (0.5 + 0.5 * self._backfill_rng.random())

    def _is_transient_lock_error(self, exc: BaseException) -> bool:
        """True only for engine-reported deadlock/serialization/lock-wait victims."""
        if self.dialect == Dialect.MYSQL:
            code = getattr(exc, "errno", None)
            if code is None and getattr(exc, "args", None):
                code = exc.args[0]
            # 1213 ER_LOCK_DEADLOCK (whole transaction rolled back),
            # 1205 ER_LOCK_WAIT_TIMEOUT (statement rolled back; we roll back the rest).
            return code in (1213, 1205)
        if self.dialect == Dialect.POSTGRES:
            code = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
            return code in ("40P01", "40001")
        return False

    class _ChunkFoldBlocked(Exception):
        """Internal retry sentinel: a PostgreSQL chunk holding the catalog
        watermark could not lock a store row within its fold lock timeout."""

    # Upper bound of the fold's lock wait on PostgreSQL (see _run_pk_range_batch).
    _PG_FOLD_LOCK_TIMEOUT_MAX_MS = 100

    def _pg_fold_lock_timeout_ms(self, cur: Any) -> int:
        """How long a PostgreSQL chunk may wait for a store row while it holds
        the watermark: a tenth of this session's ``deadlock_timeout`` (at most
        100 ms). A writer waiting for the watermark runs its deadlock check
        ``deadlock_timeout`` after its own wait began, so it can still find
        the chunk in a cycle when the chunk's wait starts within that last
        tenth (or when the writer's role sets a lower ``deadlock_timeout``);
        the writer then gets 40P01 and must retry. Narrowed, not closed."""
        cur.execute("SELECT setting::int FROM pg_catalog.pg_settings WHERE name = 'deadlock_timeout'")
        row = cur.fetchone()
        deadlock_ms = int(row[0]) if row and row[0] is not None else 1000
        return max(1, min(self._PG_FOLD_LOCK_TIMEOUT_MAX_MS, deadlock_ms // 10))

    def _run_pk_range_batch(
        self,
        cur: Any,
        plan: MaterializedViewPlan,
        spec: Any,
        base_t: str,
        pk_col: str,
        cursor_pk: int,
        upper_pk: int,
        max_pk: int,
        snapshot_isolation: bool,
    ) -> None:
        """Fold one (cursor_pk, upper_pk] range and advance the watermark.

        PostgreSQL (non-snapshot): the chunk first locks the view's catalog row
        (FOR UPDATE), holding nothing else. Writer triggers take FOR SHARE on
        that row exactly when they skip a row of the unprocessed range, so
        this waits for every writer that skipped a row (whose change the fold
        must read) and makes later skippers wait until the chunk commits
        (they then see the advanced watermark and maintain their rows
        themselves). The fold runs after that, at READ COMMITTED (pinned:
        under REPEATABLE READ or SERIALIZABLE the snapshot would predate the
        lock), so it reads every committed change of the range and no change
        of the range commits between the fold and the watermark advance;
        there is no gap to check for phantoms. The chunk never locks base
        rows or tables. While it holds the watermark it waits for store rows
        (held by writers that maintained processed rows) only briefly
        (_pg_fold_lock_timeout_ms): such a writer may be about to wait for the
        watermark, so the chunk rolls back instead (_ChunkFoldBlocked) and is
        re-run.
        """
        if not snapshot_isolation:
            if self.dialect == Dialect.POSTGRES:
                cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED;")
                # Catalog table lock first (the mode the watermark advance
                # needs), as the claim and every lifecycle operation order it,
                # so a concurrent repair/drop/register cannot wedge between
                # this row lock and the advance.
                cur.execute(f"LOCK TABLE {self.catalog_table} IN ROW EXCLUSIVE MODE;")
                self._execute_param(
                    cur,
                    bound_sql(
                        f"SELECT view_name FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT, " FOR UPDATE"
                    ),
                    (plan.view_name,),
                )
                cur.fetchall()
                cur.execute(f"SET LOCAL lock_timeout = '{self._pg_fold_lock_timeout_ms(cur)}ms';")
            elif self.dialect == Dialect.MYSQL:
                # Explicitly force REPEATABLE READ for the batch transaction so
                # SELECT ... FOR UPDATE acquires InnoDB next-key/gap locks on
                # (cursor_pk, upper_pk] even when the session runs at READ COMMITTED
                # (without gap locks, a concurrent INSERT into a PK gap inside the
                # chunk range skips trigger maintenance and is missed by the fold).
                # Fail closed on any FOR UPDATE error instead of folding unlocked.
                self._rollback()
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
                cur.execute("START TRANSACTION;")
                self._execute_param(
                    cur,
                    bound_sql(
                        f"SELECT {pk_col} FROM {base_t} WHERE {pk_col} > ", Slot.NEXT, f" AND {pk_col} <= ", Slot.NEXT, " FOR UPDATE"
                    ),
                    (cursor_pk, upper_pk),
                )
                cur.fetchall()
            elif self.dialect == Dialect.SQLITE:
                self._reserve_sqlite_writer(cur)
        still_active = 1 if upper_pk < max_pk else 0
        try:
            for tmpl in spec.chunk_sql_templates:
                self._execute_param(cur, tmpl, (cursor_pk, upper_pk))
            self._advance_backfill_watermark(cur, plan.view_name, cursor_pk, upper_pk, max_pk, still_active)
        except Exception as exc:
            if (
                not snapshot_isolation
                and self.dialect == Dialect.POSTGRES
                and self._is_lock_timeout_error(exc)
            ):
                raise self._ChunkFoldBlocked() from exc
            raise
        if not snapshot_isolation:
            self._commit()

    def _claim_non_snapshot_pk_range(
        self, cur: Any, plan: MaterializedViewPlan, base_t: str, pk_col: str
    ) -> Optional[Tuple[int, int]]:
        """Atomically observe ``[MIN(pk), MAX(pk)]`` and claim the pk-range
        watermark after every in-flight writer that saw ``backfill_cursor_pk IS NULL``
        has committed.

        Returns ``(min_pk, max_pk)`` when the table is non-empty (leaving the
        catalog committed at ``(min_pk - 1, max_pk, 1, token)``), or ``None``
        when the table is empty (leaving the catalog committed as completed
        ``(_COMPLETED_MARKER_PK, _COMPLETED_MARKER_PK, 0)``).
        """
        view_name = plan.view_name
        pg_lock_targets = (
            _postgres_base_table_lock_targets(plan, object_prefix=self.object_prefix)
            if self.dialect == Dialect.POSTGRES
            else []
        )
        attempt = 0
        while True:
            try:
                if self.dialect == Dialect.SQLITE:
                    self._reserve_sqlite_writer(cur)
                elif self.dialect == Dialect.POSTGRES:
                    # Global lock order (catalog -> base_t): catalog ROW EXCLUSIVE
                    # conflicts with register/drop/repair's SHARE ROW EXCLUSIVE
                    # (preventing AB-BA deadlocks) while staying compatible with
                    # writers' ACCESS SHARE reads; base_t SHARE waits for any
                    # in-flight writer whose trigger saw cursor IS NULL.
                    cur.execute(f"LOCK TABLE {self.catalog_table} IN ROW EXCLUSIVE MODE;")
                    if pg_lock_targets:
                        cur.execute(f"LOCK TABLE {', '.join(pg_lock_targets)} IN SHARE MODE;")
                elif self.dialect == Dialect.MYSQL:
                    # Start a fresh READ COMMITTED transaction so taking the catalog
                    # row X-lock waits for in-flight writers (whose triggers hold an
                    # S-lock on the catalog row while reading cursor IS NULL) and the
                    # subsequent non-locking MIN/MAX sees all of their committed rows
                    # without taking any locks on base_t.
                    self._rollback()
                    cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED;")
                    cur.execute("START TRANSACTION;")
                    self._execute_param(
                        cur,
                        bound_sql(
                            f"SELECT view_name FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT, " FOR UPDATE"
                        ),
                        (view_name,),
                    )
                    if cur.fetchone() is None:
                        self._rollback()
                        raise BackfillInterruptedError(
                            view_name, "the view is no longer present in the catalog"
                        )

                cur.execute(f"SELECT MIN({pk_col}), MAX({pk_col}) FROM {base_t}")
                row = cur.fetchone()
                if not row or row[0] is None or row[1] is None:
                    self._claim_backfill_watermark(
                        cur,
                        view_name,
                        self._COMPLETED_MARKER_PK,
                        self._COMPLETED_MARKER_PK,
                        active=0,
                        retry=False,
                    )
                    return None
                min_pk, max_pk = int(row[0]), int(row[1])
                cursor_pk = min_pk - 1
                self._claim_backfill_watermark(
                    cur,
                    view_name,
                    cursor_pk,
                    max_pk,
                    active=1,
                    retry=False,
                )
                return min_pk, max_pk
            except BackfillInterruptedError:
                raise
            except Exception as exc:
                if not (
                    self._is_transient_lock_error(exc)
                    or self._is_lock_timeout_error(exc)
                    or self._is_snapshot_row_changed_error(exc)
                ):
                    raise
                self._rollback()
                if attempt >= self._BACKFILL_TRANSIENT_RETRIES:
                    raise BackfillInterruptedError(
                        view_name,
                        f"could not atomically claim the pk-range backfill watermark after "
                        f"{attempt + 1} attempts: {exc!r}",
                    ) from exc
                attempt += 1
                self._backfill_sleep(self._backfill_retry_delay(attempt))

    def _begin_single_shot_backfill_tx(self, cur: Any, plan: MaterializedViewPlan) -> None:
        """Start an atomic transaction for single-shot non-snapshot backfill."""
        if self.dialect == Dialect.SQLITE:
            self._reserve_sqlite_writer(cur)
        elif self.dialect == Dialect.POSTGRES:
            cur.execute(f"LOCK TABLE {self.catalog_table} IN ROW EXCLUSIVE MODE;")
            pg_lock_targets = _postgres_base_table_lock_targets(
                plan, object_prefix=self.object_prefix
            )
            if pg_lock_targets:
                cur.execute(f"LOCK TABLE {', '.join(pg_lock_targets)} IN SHARE MODE;")
        elif self.dialect == Dialect.MYSQL:
            self._rollback()
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
            cur.execute("START TRANSACTION;")

    def _backfill_incrementally_with_cursor(
        self,
        plan: MaterializedViewPlan,
        batch_size: int,
        on_progress: Optional[Callable[[int, int], None]],
        snapshot_isolation: bool,
        cur: Any,
    ) -> int:
        spec = plan.incremental_backfill_spec
        if spec is None or batch_size <= 0:
            if not snapshot_isolation:
                self._begin_single_shot_backfill_tx(cur, plan)
            self._claim_backfill_watermark(
                cur,
                plan.view_name,
                self._COMPLETED_MARKER_PK,
                self._COMPLETED_MARKER_PK,
                active=0,
                retry=not snapshot_isolation,
                on_retry_begin=(
                    (lambda: self._begin_single_shot_backfill_tx(cur, plan))
                    if not snapshot_isolation
                    else None
                ),
            )
            for s in plan.get_populate_statements(incremental_backfill=False):
                cur.execute(s)
            if snapshot_isolation and self.dialect == Dialect.SQLITE:
                self._savepoint_release(cur, "__mv_backfill_snap")
            self._commit()
            if on_progress:
                on_progress(1, 1)
            return 1

        batches_run = 0
        if spec.mode == "pk_range_fold" and spec.pk_column:
            base_t = quote_sql_identifier(plan.view_spec.base_table, self.dialect, allow_qualified=False)
            pk_col = quote_sql_identifier(spec.pk_column, self.dialect, allow_qualified=False)
            if not snapshot_isolation:
                bounds = self._claim_non_snapshot_pk_range(cur, plan, base_t, pk_col)
                if bounds is None:
                    if not plan.view_spec.group_by_cols and not plan.view_spec.has_top_level_distinct:
                        for s in plan.get_populate_statements(incremental_backfill=False):
                            cur.execute(s)
                    self._commit()
                    return 0
                min_pk, max_pk = bounds
                cursor_pk = min_pk - 1
                total_span = max(1, max_pk - min_pk + 1)
                self._commit()
                self._backfill_watermark_claimed = True
                self._backfill_committed_watermark = (cursor_pk, max_pk)
            else:
                cur.execute(f"SELECT MIN({pk_col}), MAX({pk_col}) FROM {base_t}")
                row = cur.fetchone()
                if not row or row[0] is None or row[1] is None:
                    # Claim first (atomic vs. concurrent backfills), then record a
                    # *completed* marker: (NULL, NULL, 0) would let a later
                    # backfill fold rows that triggers have maintained since.
                    self._claim_backfill_watermark(
                        cur, plan.view_name, self._COMPLETED_MARKER_PK, self._COMPLETED_MARKER_PK, active=0,
                        retry=False,
                    )
                    if not plan.view_spec.group_by_cols and not plan.view_spec.has_top_level_distinct:
                        for s in plan.get_populate_statements(incremental_backfill=False):
                            cur.execute(s)
                    if self.dialect == Dialect.SQLITE:
                        cur.execute("RELEASE SAVEPOINT __mv_backfill_snap;")
                    self._commit()
                    return 0
                min_pk, max_pk = int(row[0]), int(row[1])
                cursor_pk = min_pk - 1
                total_span = max(1, max_pk - min_pk + 1)
                self._claim_backfill_watermark(
                    cur, plan.view_name, cursor_pk, max_pk, retry=False
                )
            while cursor_pk < max_pk:
                upper_pk = min(max_pk, cursor_pk + batch_size)
                attempt = 0
                fold_blocked = 0
                while True:
                    try:
                        self._run_pk_range_batch(
                            cur, plan, spec, base_t, pk_col,
                            cursor_pk, upper_pk, max_pk, snapshot_isolation,
                        )
                        break
                    except self._ChunkFoldBlocked:
                        # A writer holds a store row the fold needs: release
                        # the watermark and wait as that writer would (as long
                        # as it runs), never failing the backfill for it.
                        self._rollback()
                        fold_blocked += 1
                        self._backfill_sleep(self._backfill_retry_delay(min(fold_blocked, 8)))
                    except Exception as exc:
                        # A non-snapshot batch is its own transaction: the chunk
                        # fold and its watermark advance commit together. A
                        # deadlock/serialization victim has had that whole
                        # transaction rolled back, the committed watermark still
                        # gates (cursor_pk, max_pk], so re-running the identical
                        # range is exact. Anything else, or exhausting the
                        # bound, propagates to the caller's failure path.
                        if (
                            snapshot_isolation
                            or attempt >= self._BACKFILL_TRANSIENT_RETRIES
                            or not (
                                self._is_transient_lock_error(exc)
                                # PG lock_timeout (55P03) is the analogue of
                                # MySQL 1205: retry, never "taken over".
                                or self._is_lock_timeout_error(exc)
                                or self._is_concurrent_group_insert_error(exc)
                                # MariaDB 11.6+ innodb_snapshot_isolation (1020)
                                # on base_t or the backing store is a transient
                                # serialization conflict (catalog takeovers were
                                # already converted to BackfillInterruptedError
                                # inside _advance_backfill_watermark).
                                or self._is_snapshot_row_changed_error(exc)
                            )
                        ):
                            raise
                        attempt += 1
                        self._rollback()
                        self._backfill_sleep(self._backfill_retry_delay(attempt))
                batches_run += 1
                cursor_pk = upper_pk
                if not snapshot_isolation:
                    self._backfill_committed_watermark = (cursor_pk, max_pk)
                if on_progress:
                    done = min(total_span, cursor_pk - (min_pk - 1))
                    on_progress(batches_run, done)
            # No separate completion write: the last batch's compare-and-set
            # already recorded (max, max, active=0) together with its fold. An
            # unconditional write here (a new transaction after that commit)
            # would overwrite a newer owner's claim made in between.
            if snapshot_isolation and self.dialect == Dialect.SQLITE:
                self._savepoint_release(cur, "__mv_backfill_snap")
            self._commit()
            return batches_run

        elif spec.mode == "group_key_batch" and spec.distinct_group_query:
            self._claim_backfill_watermark(
                cur,
                plan.view_name,
                self._COMPLETED_MARKER_PK,
                self._COMPLETED_MARKER_PK,
                active=0,
                retry=not snapshot_isolation,
            )
            cur.execute(spec.distinct_group_query)
            all_keys = [r[0] for r in (cur.fetchall() or [])]
            if not all_keys:
                if snapshot_isolation and self.dialect == Dialect.SQLITE:
                    cur.execute("RELEASE SAVEPOINT __mv_backfill_snap;")
                self._commit()
                return 0
            for i in range(0, len(all_keys), batch_size):
                batch_keys = all_keys[i : i + batch_size]
                for tmpl in spec.chunk_sql_templates:
                    self._execute_param(cur, tmpl, batch_keys)
                if not snapshot_isolation:
                    self._commit()
                batches_run += 1
                if on_progress:
                    on_progress(batches_run, min(len(all_keys), i + batch_size))
            if snapshot_isolation and self.dialect == Dialect.SQLITE:
                self._savepoint_release(cur, "__mv_backfill_snap")
            self._commit()
            return batches_run

        elif spec.mode == "offset_batch" and spec.offset_insert_template:
            self._claim_backfill_watermark(
                cur,
                plan.view_name,
                self._COMPLETED_MARKER_PK,
                self._COMPLETED_MARKER_PK,
                active=0,
                retry=not snapshot_isolation,
            )
            offset = 0
            while True:
                self._execute_param(cur, spec.offset_insert_template, (batch_size, offset))
                rc = getattr(cur, "rowcount", None)
                if rc is not None and rc >= 0:
                    inserted = int(rc)
                else:
                    cur.execute(f"SELECT COUNT(*) FROM {plan.backing_table_name}")
                    cnt_row = cur.fetchone()
                    total_now = int(cnt_row[0]) if cnt_row and cnt_row[0] is not None else 0
                    inserted = max(0, total_now - offset)
                if not snapshot_isolation:
                    self._commit()
                if inserted == 0:
                    break
                batches_run += 1
                offset += inserted
                if on_progress:
                    on_progress(batches_run, offset)
                if inserted < batch_size:
                    break
            if snapshot_isolation and self.dialect == Dialect.SQLITE:
                self._savepoint_release(cur, "__mv_backfill_snap")
            self._commit()
            return batches_run

        if not snapshot_isolation:
            self._begin_single_shot_backfill_tx(cur, plan)
        self._claim_backfill_watermark(
            cur,
            plan.view_name,
            self._COMPLETED_MARKER_PK,
            self._COMPLETED_MARKER_PK,
            active=0,
            retry=not snapshot_isolation,
            on_retry_begin=(
                (lambda: self._begin_single_shot_backfill_tx(cur, plan))
                if not snapshot_isolation
                else None
            ),
        )
        for s in plan.get_populate_statements(incremental_backfill=False):
            cur.execute(s)
        if snapshot_isolation and self.dialect == Dialect.SQLITE:
            cur.execute("RELEASE SAVEPOINT __mv_backfill_snap;")
        self._commit()
        if on_progress:
            on_progress(1, 1)
        return 1

    @staticmethod
    def _normalize_accept(codes: Optional[Sequence[str] | str]) -> Optional[Tuple[str, ...]]:
        if codes is None:
            return None
        if isinstance(codes, str):
            codes = [codes]
        return tuple(sorted({str(c).strip() for c in codes if str(c).strip()}))

    def _effective_accept(
        self,
        v_spec: ViewSpec,
        catalog: Dict[str, Dict[str, Any]],
        explicit: Optional[Sequence[str] | str],
    ) -> Tuple[str, ...]:
        """Limitation codes accepted for one view: the explicit argument when
        given, else the manager default plus the codes stored with the
        installed view of that name -- only when they were accepted for the
        same definition. A changed definition needs an explicit acceptance
        again (the stored codes were consent to the old one)."""
        exp = self._normalize_accept(explicit)
        if exp is not None:
            return exp
        entry = catalog.get(self._resolve_catalog_name(v_spec.view_name, catalog)) or {}
        stored: Sequence[str] = ()
        if entry.get("accepted_limitations") and entry.get("accepted_definition") == _definition_digest(
            v_spec.original_select_sql or v_spec.raw_select_sql,
            dialect=self.dialect,
        ):
            stored = entry["accepted_limitations"]
        return tuple(sorted(set(self.accept_limitations) | set(stored)))

    def _compile_view(
        self,
        schemas: Dict[str, TableSchema],
        view: Any,
        *,
        accept: Sequence[str],
        ignore: bool,
        strict: bool = False,
        watermark_catalog_table: Optional[str] = None,
        plain_views: Optional[Mapping[str, str]] = None,
        current_schema: Optional[str] = None,
        session_pins: Optional[Tuple[Tuple[str, int], ...]] = None,
        strict_dml: bool = False,
    ) -> MaterializedViewPlan:
        view = self._classify_native_functions(schemas, view, plain_views=plain_views, current_schema=current_schema)
        if session_pins is not None and isinstance(view, ViewSpec):
            view = _with_session_pins(view, session_pins, strict_dml)
        if self.dialect == Dialect.POSTGRES:
            schemas = self._pg_with_source_schemas(schemas)
        eff_ev = (
            with_probed_pg_nondet_collations(self.conn, self.engine_version)
            if self.dialect == Dialect.POSTGRES
            else self.engine_version
        )
        def compile_spec(spec: Any) -> MaterializedViewPlan:
            return generate_materialized_view(
                schemas,
                spec,
                dialect=self.dialect,
                ignore_limitations=ignore,
                accept_limitations=accept,
                silence_diagnostics=getattr(self, "silence_diagnostics", ()),
                object_prefix=self.object_prefix,
                strict=strict,
                engine_version=eff_ev,
                watermark_catalog_table=watermark_catalog_table,
                pg_fillfactor=getattr(self, "pg_fillfactor", 80),
                sqlite_strict_backing=getattr(self, "sqlite_strict_backing", False),
                sqlite_without_rowid=getattr(self, "sqlite_without_rowid", True),
                repair_fence_catalog_table=self.catalog_table if self.dialect == Dialect.POSTGRES else None,
                plain_views=plain_views,
                current_schema=current_schema,
            )

        plan = (
            _compile_on_engine_dependencies(compile_spec, view, self.conn, self.subdialect.value)
            if isinstance(view, ViewSpec) and view.engine_tables
            else compile_spec(view)
        )
        if self.dialect == Dialect.POSTGRES:
            if isinstance(view, ViewSpec) and view.bound_guc_output_error:
                raise UnsupportedMaterializedViewError(
                    f"View {view.view_name!r}: {view.bound_guc_output_error}"
                )
            # Every path that installs, replaces, repairs or re-validates a view
            # compiles it here: a subscription target is refused at registration,
            # refused by repair_view() and reported "invalid" by check_schema_drift().
            # The view's own backing and auxiliary tables must not be subscribed
            # either (the subscription would also write derived rows).
            self._refuse_subscription_targets(
                plan.view_name,
                [
                    *_postgres_base_table_lock_targets(plan, object_prefix=self.object_prefix),
                    plan.backing_table_name,
                    *plan.auxiliary_table_names,
                ],
            )
        self._refuse_unresolvable_qualified_sources(plan)
        self._refuse_without_temporary_tables(plan)
        return plan

    def _refuse_without_temporary_tables(self, plan: MaterializedViewPlan) -> None:
        """The triggers of ``plan`` create temporary tables (the MariaDB fresh refresh) with the
        privileges of their definer, the account registering them: refuse the view now, while
        the account cannot create one in this database, instead of failing the first write.

        A trigger another account fires runs with no role of its definer, so the probe runs with
        none (the definer's own session would keep its active role)."""
        if not plan.trigger_temporary_tables or self._emulated_server:
            return
        probe = f"`__matview_probe_{uuid.uuid4().hex}`"  # no table of the session has this name
        with self._cursor() as cur:
            cur.execute("SELECT CURRENT_ROLE(), CURRENT_USER(), DATABASE()")
            role, account, database = cur.fetchone()
            if role is not None:
                cur.execute("SET ROLE NONE")
            try:
                cur.execute(f"CREATE TEMPORARY TABLE {probe} (a INT)")
                cur.execute(f"DROP TEMPORARY TABLE {probe}")
            except Exception as exc:  # the driver's error class: any failure means the triggers would fail too
                user, _, host = str(account).rpartition("@")
                raise UnsupportedMaterializedViewError(
                    f"View '{plan.view_name}' is refreshed through a temporary table its triggers create "
                    f"at every write, and this account cannot create one in a trigger ({exc}). Run: "
                    f"GRANT CREATE TEMPORARY TABLES ON `{database}`.* TO '{user}'@'{host}' (to the account "
                    f"itself: a privilege held through a role does not apply inside a trigger)."
                ) from exc
            finally:
                if role is not None:
                    cur.execute("SET ROLE `" + str(role).replace("`", "``") + "`")

    def _classify_native_functions(
        self,
        schemas: Dict[str, TableSchema],
        view: Any,
        *,
        plain_views: Optional[Mapping[str, str]] = None,
        current_schema: Optional[str] = None,
    ) -> Any:
        """Ask the engine catalog whether unmodelled function calls are
        aggregates (see matview.native_functions); refuse when it cannot tell.
        Calls on an engine without a readable catalog are recorded on the
        spec (``unclassified_functions``) and force the exact full refresh."""
        spec = view
        if isinstance(view, str):
            # Parsed exactly as generate_materialized_view would (plain views
            # inlined); a spec that references no plain view is kept as is
            # there, so the classification survives.
            spec = parse_view_definition(
                view,
                known_tables={k.lower() for k in schemas},
                dialect=self.dialect,
                plain_views=plain_views,
                current_schema=current_schema,
                schemas=schemas,
            )
        if not isinstance(spec, ViewSpec):
            return view
        if self.dialect == Dialect.POSTGRES:
            enforce_pg_function_volatility(self.conn, spec)
            spec = self._with_catalog_set_returning(spec)
        if self.dialect == Dialect.SQLITE:
            spec = with_sqlite_builtin_functions(self.conn, with_sqlite_function_classes(self.conn, spec))
        if self.dialect != Dialect.MYSQL:
            overridden = overridden_modelled_functions(self.conn, spec, self.dialect)
            if overridden:
                spec = replace(spec, unclassified_functions=tuple(overridden), functions_classified=True)
        if (
            self.dialect == Dialect.SQLITE
            and not spec.additional_views
            and not unclassified_calls(spec, self.dialect)
            and not set_returning_functions(spec, self.dialect)
        ):
            return self._with_bound_view(spec)
        is_mariadb = self.subdialect == EngineSubdialect.MARIADB
        spec = apply_catalog_classification(
            spec,
            self.dialect,
            lambda calls: classify_native_functions(self.conn, self.dialect, is_mariadb, calls),
        )
        return self._with_bound_view(spec)

    def _with_catalog_set_returning(self, spec: ViewSpec) -> ViewSpec:
        """Record the calls of ``spec`` (and its additional views) that
        ``pg_proc`` marks set-returning; see native_functions.set_returning_functions."""
        additional = tuple(self._with_catalog_set_returning(a) for a in spec.additional_views)
        if additional != spec.additional_views:
            spec = replace(spec, additional_views=additional)
        found = catalog_set_returning_functions(self.conn, spec)
        return replace(spec, catalog_set_returning=found) if found else spec

    def _with_bound_view(self, spec: ViewSpec) -> ViewSpec:
        """``spec`` with what the engine binds (see _with_bound_view). SQLite
        reads its schema afresh (the private bind database replays it); the
        connection's transaction, if any, is the manager's own."""
        if self._emulated_server:
            return spec
        session: binding.RegistrationSession | binding.CannotBind
        if self.dialect == Dialect.SQLITE:
            session = binding.capture_session(self.conn, owned_transaction=True, engine="sqlite")
        else:
            session = self._bind_session or binding.CannotBind(
                binding.BindFailure.CALLER_BUSY, "the connection was never idle while this manager used it"
            )
        return _with_bound_view(spec, session, self._bind_connect, self.subdialect)

    def _trigger_relation_mismatch(self, plan: MaterializedViewPlan) -> Optional[str]:
        """How the tables carrying ``plan``'s maintenance triggers, read from
        the engine's trigger catalog, differ from the engine's dependencies of
        the view: ``triggers_missing`` (a dependency has none),
        ``triggers_orphaned`` (another table has one) or None (equal). Plans
        compiled without a live server (an emulation) are not checked."""
        for p in plan.sub_plans or (plan,):
            expected = {(schema, name) for schema, name, _ in p.view_spec.engine_tables}
            if not expected:
                continue
            function_schema = None
            if self.dialect == Dialect.POSTGRES:
                with self._cursor() as cur:
                    function_schema = self._pg_resolve_catalog_schema_meta(cur)[1]
            found = binding.trigger_relations(
                self.conn, self.subdialect.value, p.trigger_names, sorted({s for s, _ in expected}), function_schema
            )
            if isinstance(found, binding.CannotBind):
                raise UnsupportedMaterializedViewError(f"View {p.view_name!r}: the trigger catalog {found}")
            own = {n.lower() for n in (p.view_name, p.db_view_name, p.backing_table_name, *p.auxiliary_table_names) if n}
            installed = {t for t in found if t[1].lower() not in own}
            if missing := expected - installed:
                # Tables only the reader view reads (when queried) need none; a
                # partition only when every partitioned table is such a table.
                read_time = _read_time_relations(p, self.conn, self.subdialect.value, self.dialect)
                partitioned = {(s, n) for s, n, k in p.view_spec.engine_tables if k == "partitioned table"}
                partitions = {(s, n) for s, n, k in p.view_spec.engine_tables if k == "partition"}
                if missing - read_time - (partitions if partitioned <= read_time else set()):
                    return "triggers_missing"
            if installed - expected:
                return "triggers_orphaned"
        return None

    def _trigger_drift_of(
        self, view_name: str, plan: MaterializedViewPlan, trigger_drift: Mapping[str, str]
    ) -> Optional[str]:
        """Why the maintenance triggers of the installed view ``view_name`` (``plan`` recompiled under
        the current schemas) are not where and how they must be, or None. The one definition of trigger
        drift that ``check_schema_drift``, ``sync_views`` and ``repair_view`` share: ``trigger_drift`` (from
        ``_views_trigger_drift``: a recorded trigger or function is absent or altered) first, then a trigger
        carried by a table the engine does not report as a dependency of the view (a renamed table keeps
        its triggers under their names)."""
        return trigger_drift.get(view_name) or self._trigger_relation_mismatch(plan)

    def _check_trigger_relations(self, plan: MaterializedViewPlan) -> None:
        """Postcondition of installing ``plan``: its maintenance triggers are
        on exactly the tables the engine reports the view depends on. A
        difference is a matview defect: the registration fails (and is rolled
        back) instead of missing writes."""
        mismatch = self._trigger_relation_mismatch(plan)
        if mismatch is not None:
            raise UnsupportedMaterializedViewError(
                f"View {plan.view_name!r}: the maintenance triggers matview installed do not match the tables the "
                f"engine reports the view reads ({mismatch.replace('_', ' ')}); nothing was registered. This is a "
                f"matview defect: please report it."
            )

    def _check_stored_types(self, plan: MaterializedViewPlan) -> None:
        """Postcondition of installing ``plan``: the materialized view, as
        users read it, has exactly the bound types and collations of the
        original view's output columns, read back from the engine's catalog in
        the installing transaction. A difference is a matview defect: the
        registration fails (and is rolled back) instead of storing other
        values than the live view returns."""
        engine = self.subdialect.value
        for p in (plan, *plan.sub_plans):
            expected = [t for _, t in p.view_spec.native_result_types]
            if not expected:
                continue
            relation = (p.db_view_name or p.view_name) if p.reader_view_ddl else p.backing_table_name
            if self.dialect == Dialect.POSTGRES:
                relation = _created_relation_sql(p, relation, self.dialect)
            read = binding.relation_outputs(self.conn, engine, relation)
            if isinstance(read, binding.CannotBind):
                raise UnsupportedMaterializedViewError(f"View {p.view_name!r}: the installed view {read}")
            if not p.reader_view_ddl:
                wanted = {c.lower() for c in p.user_columns}
                read = tuple(o for o in read if o.name.lower() in wanted)
            stored = [o.column_type(engine) for o in read]
            if stored != expected:
                names = [n for n, _ in p.view_spec.native_result_types]
                diff = "; ".join(
                    f"{names[i] if i < len(names) else '?'}: stored {stored[i] if i < len(stored) else 'nothing'}, "
                    f"engine {expected[i] if i < len(expected) else 'nothing'}"
                    for i in range(max(len(stored), len(expected)))
                    if stored[i:i + 1] != expected[i:i + 1]
                )
                raise UnsupportedMaterializedViewError(
                    f"View {p.view_name!r}: matview would store other column types than the view returns ({diff}); "
                    f"nothing was registered. This is a matview defect: please report it."
                )

    def _stored_plan(
        self,
        schemas: Dict[str, TableSchema],
        entry: Dict[str, Any],
        *,
        plain_views: Optional[Mapping[str, str]] = None,
        current_schema: Optional[str] = None,
        exclude_views: Sequence[str] = (),
    ) -> MaterializedViewPlan:
        """Recompile an installed view under exactly the limitation codes it
        was installed with (not the manager's current defaults); never a
        blanket override."""
        if plain_views is None:
            excl = list(exclude_views) if exclude_views else [entry["view_name"]]
            plain_views, current_schema = self._fetch_plain_views(exclude_views=excl)
        # The column types of a quotient or a concatenation are those of the session that registered the view:
        # the recompile (drift check, repair, sync) binds under the stored settings, not the caller's.
        pins = entry.get("session_pins")
        session = self._bind_session
        if pins and isinstance(session, binding.RegistrationSession):
            stored = {name: str(value) for name, value in pins}
            self._bind_session = replace(
                session, settings=tuple((name, stored.get(name, value)) for name, value in session.settings)
            )
        try:
            return self._compile_view(
                schemas,
                entry["view_sql"],
                accept=self._stored_accept(entry),
                ignore=self.ignore_limitations,
                plain_views=plain_views,
                current_schema=current_schema,
                session_pins=pins,
                strict_dml=entry.get("strict_dml", False),
            )
        finally:
            self._bind_session = session

    def _stored_accept(self, entry: Dict[str, Any]) -> Tuple[str, ...]:
        # The per-code result contract (weaker result guarantees such as
        # FLOAT_REASSOCIATION_ALLOWED) is the one the view was installed
        # under, never widened by this manager's current defaults: a manager
        # created with accept_limitations must not reconstruct, check or
        # repair an exact view as relaxed. Other accepted engine limitations
        # (e.g. MYSQL_FK_CASCADE_NO_TRIGGER) keep coming from both.
        manager_codes = {c for c in self.accept_limitations if c not in PER_CODE_OPT_IN_LIMITATIONS}
        return tuple(sorted(set(entry.get("accepted_limitations") or ()) | manager_codes))

    @_manager_read_operation
    def get_diagnostics(self, view_name: Optional[str] = None) -> Dict[str, List[Any]]:
        """Strategy diagnostics (matview.diagnostics.Diagnostic) of installed
        views, reconstructed from their stored definitions and accepted
        limitation codes: ``{view_name: [Diagnostic, ...]}``. Not emitted as
        warnings. A view that no longer compiles, or whose installed strategy
        differs from the recompiled one, maps to an empty list (see
        check_schema_drift; repair_view rebuilds it)."""
        import warnings as _warnings

        schemas = self.fetch_schema()
        catalog = self.get_catalog()
        names = [self._resolve_user_view_name(view_name, catalog)] if view_name else list(catalog)
        out: Dict[str, List[Any]] = {}
        for name in names:
            entry = catalog.get(name)
            if entry is None:
                raise KeyError(f"View {view_name!r} is not registered in {self.catalog_table}")
            try:
                with _warnings.catch_warnings():
                    _warnings.simplefilter("ignore")
                    plan = self._stored_plan(schemas, entry)
            except Exception:
                out[name] = []
                continue
            if plan.strategy.value != entry.get("strategy"):
                # The installed view is not what its stored definition and
                # acceptance compile to now (drifted, or its acceptance record
                # changed): its recompiled diagnostics would describe a plan
                # that is not installed. Report nothing until repair_view()
                # rebuilds it (check_schema_drift reports the state).
                out[name] = []
                continue
            out[name] = list(plan.strategy_diagnostics)
        return out

    def _register_single_view_spec(
        self,
        v_spec: ViewSpec,
        schemas: Dict[str, TableSchema],
        populate: bool,
        incremental_backfill: bool,
        batch_size: int,
        on_progress: Optional[Callable[[int, int], None]],
        force_rebuild: bool,
        effective_ignore: bool,
        effective_strict: bool = False,
        compiled_plan: Optional[MaterializedViewPlan] = None,
        accept_limitations: Optional[Sequence[str]] = None,
    ) -> MaterializedViewPlan:
        if self.dialect == Dialect.POSTGRES and dbapi_transaction_state(self.conn) is False:
            # A later view of a multi-view call (the previous one committed):
            # open its transaction pinned to READ COMMITTED (see
            # _lock_catalog_for_change).
            self._lock_catalog_for_change()
        catalog = self.get_catalog()
        if compiled_plan is not None:
            plan = compiled_plan
        else:
            plan = self._compile_view(
                schemas,
                v_spec,
                accept=self._effective_accept(v_spec, catalog, accept_limitations),
                ignore=effective_ignore,
                strict=effective_strict,
                watermark_catalog_table=self.catalog_table if (incremental_backfill or not populate) else None,
            )
        self._refuse_mysql_temporary_shadows(_base_table_names(plan))
        sig = self._compute_signature(plan, schemas)

        existing = catalog.get(plan.view_name)
        if existing and existing["signature_hash"] == sig and not force_rebuild:
            if self._is_backfill_incomplete(existing):
                # Re-registering must not silently adopt an interrupted,
                # concurrently running, or unpopulated backfill as complete.
                self._refuse_unless_backfill_unclaimed(existing, plan.view_name)
                if populate:
                    raise BackfillInterruptedError(
                        plan.view_name,
                        "its backfill has not started or completed yet (registered unpopulated or "
                        "stopped before claiming); run backfill_incrementally(), repair_view(), or "
                        "register_view(..., force_rebuild=True)",
                        None,
                        None,
                    )
            return plan

        if existing:
            refusal = self._replacement_refusal(plan.view_name, existing, populate, incremental_backfill)
            if refusal is not None:
                raise refusal
        # A published generation is dropped inside the same transaction that
        # builds and populates its replacement (SQLite and PostgreSQL have
        # transactional DDL), so a failure at any stage restores it and
        # readers never see it missing. Only an incomplete generation (nothing
        # correct published) is dropped and committed first where that is not
        # possible: on MySQL/MariaDB, or before an incremental backfill.
        atomic_replacement = self.dialect in (Dialect.SQLITE, Dialect.POSTGRES) and not (
            populate and incremental_backfill
        )
        if existing and not atomic_replacement:
            self._drop_view(plan.view_name, check_dependents=False)

        # Install structure, maintenance triggers, single-shot backfill, and catalog record
        # inside a single atomic transaction so concurrent readers/writers never observe an
        # un-triggered or double-counted window between trigger attachment and population.
        with self._cursor() as cur:
            created_objects: List[Tuple[str, str]] = []
            catalog_inserted = False
            # MySQL/MariaDB: every DDL statement commits, so the registration
            # cannot be one transaction. Its catalog row is committed first,
            # as pending (NULL, NULL, backfill_active=1): an interrupted
            # registration (error, lost connection, killed client) stays
            # recorded, reported by check_schema_drift() and finished or
            # removed by repair_view() / force_rebuild / drop_view(), and
            # watermark-gated triggers skip all work until the population
            # claims it. The population then runs under shared locks on the
            # base tables (backfill_incrementally's MySQL snapshot mode) and
            # rebuilds the store from scratch, discarding whatever the
            # triggers applied before it, so a write committed at any point
            # of the registration is counted exactly once.
            mysql_pending_first = self.dialect == Dialect.MYSQL
            try:
                # sqlite3 does not open a transaction for DDL, so without an
                # explicit reservation every CREATE commits on its own and an
                # independent writer can commit after the maintenance triggers
                # exist but before the initial population reads the base
                # tables: its row is then applied by the trigger and again by
                # the population.
                self._reserve_sqlite_writer(cur)
                stored_view_sql = self._serialize_view_sql_with_indexes(plan)
                pending_backfill = (not populate) or incremental_backfill or mysql_pending_first
                init_cursor = None if pending_backfill else self._COMPLETED_MARKER_PK
                init_max = None if pending_backfill else self._COMPLETED_MARKER_PK
                init_active = 1 if pending_backfill else 0
                catalog_insert_sql = bound_sql(f"""
                    INSERT INTO {self.catalog_table} (
                        view_name, view_sql, strategy, signature_hash, backing_table,
                        aux_tables_json, trigger_names_json, function_names_json, trigger_ddls_json,
                        backfill_cursor_pk, backfill_max_pk, backfill_active,
                        accepted_limitations_json, partitions_json, session_pins_json
                    ) VALUES (""", Slot.EVERY, """)
                    """)
                accepted_lim_json = json.dumps({
                    "definition": _definition_digest(
                        plan.view_spec.original_select_sql or plan.view_spec.raw_select_sql,
                        dialect=self.dialect,
                    ),
                    "codes": sorted({lim.code for lim in plan.limitations}),
                })

                def _make_catalog_params(parts_json: Optional[str]) -> Tuple[Any, ...]:
                    return (
                        plan.view_name,
                        stored_view_sql,
                        plan.strategy.value,
                        sig,
                        plan.backing_table_name,
                        json.dumps(plan.auxiliary_table_names),
                        json.dumps(plan.trigger_names),
                        json.dumps(plan.function_names),
                        json.dumps(plan.trigger_ddls),
                        init_cursor,
                        init_max,
                        init_active,
                        accepted_lim_json,
                        parts_json,
                        json.dumps({"pins": plan.view_spec.session_pins, "strict_dml": plan.view_spec.strict_dml}),
                    )

                if existing and atomic_replacement:
                    self._drop_registered_objects(cur, plan.view_name, existing)
                if mysql_pending_first:
                    self._execute_param(cur, catalog_insert_sql, _make_catalog_params(None))
                    catalog_inserted = True
                    self._commit()
                for stmt in plan.create_structure_statements():
                    obj = _extract_created_object(stmt, dialect=self.dialect)
                    cur.execute(stmt)
                    if obj:
                        created_objects.append(obj)
                self._check_stored_types(plan)

                for stmt in plan.trigger_ddls:
                    obj = _extract_created_object(stmt, dialect=self.dialect)
                    cur.execute(self._mysql_maintenance_trigger_first(cur, stmt, plan.trigger_names))
                    if obj:
                        created_objects.append(obj)
                self._check_trigger_relations(plan)

                if self.dialect == Dialect.MYSQL and catalog_inserted:
                    snap_tables = (
                        [t for _s, t, _k in plan.view_spec.engine_tables]
                        if plan.view_spec.engine_tables
                        else list(plan.view_spec.referenced_tables)
                    )
                    my_parts_snapshot = self._mysql_snapshot_partitions(cur, snap_tables)
                    if my_parts_snapshot is not None:
                        self._execute_param(
                            cur,
                            bound_sql(
                                f"UPDATE {self.catalog_table} SET partitions_json = ",
                                Slot.NEXT,
                                " WHERE view_name = ",
                                Slot.NEXT,
                            ),
                            (json.dumps(my_parts_snapshot), plan.view_name),
                        )

                if not catalog_inserted:
                    # On PostgreSQL, snapshot the source tables' partition trees
                    # AFTER trigger installation (which holds SHARE ROW EXCLUSIVE
                    # on the base tables and partitions) so the recorded partition
                    # set matches both installed triggers and initial population.
                    parts_snapshot = (
                        self._pg_snapshot_partitions(
                            cur,
                            _postgres_base_table_lock_targets(
                                plan, object_prefix=self.object_prefix
                            ),
                        )
                        if self.dialect == Dialect.POSTGRES
                        else None
                    )
                    parts_json = json.dumps(parts_snapshot) if parts_snapshot is not None else None
                    self._execute_param(cur, catalog_insert_sql, _make_catalog_params(parts_json))
                    catalog_inserted = True

                if populate:
                    if incremental_backfill or mysql_pending_first:
                        self._commit()
                        use_snap = not (
                            incremental_backfill
                            and plan.incremental_backfill_spec
                            and plan.incremental_backfill_spec.mode == "pk_range_fold"
                            and plan.has_watermark_triggers
                        )
                        if self.dialect == Dialect.MYSQL and use_snap:
                            self._mysql_locked_population(
                                plan, batch_size if incremental_backfill else 0, on_progress
                            )
                        else:
                            self.backfill_incrementally(
                                plan,
                                batch_size=batch_size,
                                on_progress=on_progress,
                                snapshot_isolation=use_snap,
                            )
                    else:
                        with self._maintenance_session(plan):
                            for stmt in plan.get_populate_statements(incremental_backfill=False):
                                cur.execute(stmt)
                        self._commit()
                else:
                    self._commit()
            except Exception as exc:
                self._rollback()
                # MySQL/MariaDB DDL is not transactional, so a failed
                # registration drops what it created. Not when the backfill
                # was refused or taken over: the committed catalog row and
                # objects then belong to another session (a repair_view,
                # rebuild or concurrent backfill), and dropping them would
                # destroy that session's view.
                if self.dialect == Dialect.MYSQL and not isinstance(exc, BackfillInterruptedError):
                    # Verify no concurrent session claimed, repaired, or replaced
                    # our committed catalog row before cleaning up objects.
                    still_owned_by_us = True
                    if catalog_inserted:
                        try:
                            self._execute_param(
                                cur,
                                bound_sql(
                                    f"SELECT backfill_cursor_pk, signature_hash "
                                    f"FROM {self.catalog_table} WHERE view_name = ", Slot.NEXT
                                ),
                                (plan.view_name,),
                            )
                            cat_row = cur.fetchone()
                            if cat_row is not None and (cat_row[0] is not None or cat_row[1] != sig):
                                still_owned_by_us = False
                        except Exception:
                            still_owned_by_us = False
                    if still_owned_by_us:
                        # Objects first, the catalog row last: if this cleanup
                        # is interrupted too, the row still records them.
                        for kind, name in reversed(created_objects):
                            try:
                                if kind == "trigger":
                                    cur.execute(build_drop_sql("TRIGGER", name, dialect=self.dialect, allow_qualified=False))
                                elif kind == "view":
                                    cur.execute(build_drop_sql("VIEW", name, dialect=self.dialect, allow_qualified=False))
                                elif kind == "table":
                                    cur.execute(build_drop_sql("TABLE", name, dialect=self.dialect, allow_qualified=False))
                            except Exception:
                                pass
                        if catalog_inserted:
                            try:
                                self._execute_param(
                                    cur,
                                    bound_sql(
                                        f"DELETE FROM {self.catalog_table} "
                                        "WHERE view_name = ", Slot.NEXT, " AND backfill_cursor_pk IS NULL "
                                        "AND signature_hash = ", Slot.NEXT
                                    ),
                                    (plan.view_name, sig),
                                )
                            except Exception:
                                pass
                        self._commit()
                raise
        return plan

    def _mysql_locked_population(
        self,
        plan: MaterializedViewPlan,
        batch_size: int,
        on_progress: Optional[Callable[[int, int], None]],
    ) -> None:
        """Populate a pending MySQL/MariaDB view under shared locks on its base tables.

        One transaction (``backfill_incrementally``'s MySQL snapshot mode,
        batched only when ``batch_size`` > 0). A deadlock, lock-wait timeout or
        snapshot conflict with a concurrent writer rolls it back whole,
        leaving the view pending, and it is re-run from scratch (bounded, as in
        repair_view); then the engine error propagates.
        """
        attempt = 0
        while True:
            try:
                self.backfill_incrementally(
                    plan, batch_size=batch_size, on_progress=on_progress, snapshot_isolation=True
                )
                return
            except BackfillInterruptedError:
                raise
            except Exception as exc:
                if attempt >= self._BACKFILL_TRANSIENT_RETRIES or not (
                    self._is_transient_lock_error(exc)
                    or self._is_lock_timeout_error(exc)
                    or self._is_concurrent_group_insert_error(exc)
                    or self._is_snapshot_row_changed_error(exc)
                ):
                    raise
            attempt += 1
            self._backfill_sleep(self._backfill_retry_delay(attempt))

    @_manager_owned_operation("register_view")
    def register_view(
        self,
        view_sql: ViewSpec | str,
        schema_sql: Optional[str] = None,
        populate: bool = True,
        incremental_backfill: bool = False,
        batch_size: int = 500,
        on_progress: Optional[Callable[[int, int], None]] = None,
        force_rebuild: bool = False,
        ignore_limitations: Optional[bool] = None,
        indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
        strict: Optional[bool] = None,
        accept_limitations: Optional[Sequence[str]] = None,
    ) -> MaterializedViewPlan:
        """
        Safely installs or updates one or more materialized views on the connected database.
        Supports both single-view and multi-view SQL scripts seamlessly.

        ``accept_limitations`` names limitation codes accepted explicitly;
        codes in ``PER_CODE_OPT_IN_LIMITATIONS`` (best-effort results) are
        only overridden this way, never by ``ignore_limitations``. When it is
        None, the manager's ``accept_limitations`` plus the codes stored with
        an installed view of the same name apply. The overridden codes are
        stored with the view.
        """
        effective_ignore = (
            self.ignore_limitations if ignore_limitations is None else ignore_limitations
        )
        effective_strict = self.strict if strict is None else strict
        schemas = self.fetch_schema(extra_schema_sql=schema_sql)
        catalog_for_pv = self.get_catalog()
        plain_views, cur_schema = self._fetch_plain_views(
            extra_schema_sql=schema_sql,
            exclude_views=list(catalog_for_pv.keys()),
        )
        if self.dialect == Dialect.POSTGRES:
            if isinstance(view_sql, str):
                view_sql = binding.pg_canonicalize_overlong_identifiers(self.conn, view_sql)
            elif not isinstance(view_sql, ViewSpec):
                view_sql = [
                    binding.pg_canonicalize_overlong_identifiers(self.conn, item)
                    if isinstance(item, str)
                    else item
                    for item in view_sql
                ]
        specs = parse_view_definitions(
            view_sql,
            known_tables={k.lower() for k in schemas},
            indexes=indexes,
            dialect=self.dialect,
            plain_views=plain_views,
            current_schema=cur_schema,
            schemas=schemas,
        )
        sub_plans: List[MaterializedViewPlan] = []
        for vs in specs:
            sub_plans.append(
                self._register_single_view_spec(
                    vs,
                    schemas=schemas,
                    populate=populate,
                    incremental_backfill=incremental_backfill,
                    batch_size=batch_size,
                    on_progress=on_progress,
                    force_rebuild=force_rebuild,
                    effective_ignore=effective_ignore,
                    effective_strict=effective_strict,
                    accept_limitations=accept_limitations,
                )
            )
        if len(sub_plans) == 1:
            return sub_plans[0]
        p0 = sub_plans[0]
        return MaterializedViewPlan(
            dialect=p0.dialect,
            strategy=p0.strategy,
            view_spec=p0.view_spec,
            backing_table_name=p0.backing_table_name,
            backing_table_ddl=p0.backing_table_ddl,
            auxiliary_table_ddls=[d for sp in sub_plans for d in sp.auxiliary_table_ddls],
            index_ddls=[d for sp in sub_plans for d in sp.index_ddls],
            initial_populate_sqls=[d for sp in sub_plans for d in sp.initial_populate_sqls],
            trigger_ddls=[d for sp in sub_plans for d in sp.trigger_ddls],
            readonly_trigger_ddls=[d for sp in sub_plans for d in sp.readonly_trigger_ddls],
            user_columns=p0.user_columns,
            reader_view_ddl=p0.reader_view_ddl,
            incremental_backfill_spec=p0.incremental_backfill_spec,
            auxiliary_table_names=[n for sp in sub_plans for n in sp.auxiliary_table_names],
            trigger_names=[n for sp in sub_plans for n in sp.trigger_names],
            function_names=[n for sp in sub_plans for n in sp.function_names],
            limitations=[lim for sp in sub_plans for lim in sp.limitations],
            object_prefix=p0.object_prefix,
            db_view_name=p0.db_view_name,
            index_names=[n for sp in sub_plans for n in sp.index_names],
            user_indexes=p0.user_indexes,
            sub_plans=sub_plans,
            strategy_diagnostics=[d for sp in sub_plans for d in sp.strategy_diagnostics],
            trigger_temporary_tables=[t for sp in sub_plans for t in sp.trigger_temporary_tables],
            utc_maintenance=all(sp.utc_maintenance for sp in sub_plans),
            session_pins=union_session_pins(sub_plans),
        )

    # ``sync_views`` statuses that are not drift: the view was brought to the definition, or is unchanged and
    # maintained (an unfinished backfill is running elsewhere, not broken by DDL).
    _SYNC_OUTCOMES = frozenset({"created", "updated", "unchanged", "dropped", "backfill_incomplete"})

    @_manager_owned_operation("sync_views")
    def sync_views(
        self,
        view_sqls: Sequence[ViewSpec | str] | ViewSpec | str,
        schema_sql: Optional[str] = None,
        prune_removed: bool = False,
        incremental_backfill: bool = False,
        batch_size: int = 500,
        ignore_limitations: Optional[bool] = None,
        indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
        strict: Optional[bool] = None,
        accept_limitations: Optional[Sequence[str]] = None,
    ) -> Dict[str, str]:
        """
        Declaratively synchronizes a collection of materialized view definitions against
        the connected database (supporting multi-view SQL files/strings as well).
        Returns a status map `{view_name: "created" | "updated" | "unchanged" |
        "backfill_incomplete" | "triggers_missing" | "triggers_disabled" |
        "triggers_modified" | "triggers_out_of_order" | "triggers_orphaned" |
        "partitions_changed" | "dropped"}`
        ("triggers_missing": maintenance triggers or helper functions of an unchanged view are gone;
        "triggers_disabled": a PostgreSQL maintenance trigger is not ENABLE ALWAYS (disabled, ENABLE REPLICA or plain ENABLE);
        "triggers_modified": a PostgreSQL maintenance/helper function body, `search_path`, or trigger
        definition was altered out of band; "triggers_out_of_order": a newer SQLite user trigger
        that writes a source table fires before the maintenance trigger, or a MySQL/MariaDB
        `PRECEDES` user trigger writes another join source first; "triggers_orphaned": a PostgreSQL
        maintenance trigger is on a DETACHed partition; "partitions_changed": a PostgreSQL source
        table's partition set changed out of band, e.g. `DROP TABLE` on a partition; repair any of
        these with `repair_view()`);
        "backfill_incomplete" means the definition
        is current but a pk-range backfill is running elsewhere or was interrupted
        (repair with `repair_view()`). ``accept_limitations`` behaves as in
        `register_view()`.
        """
        effective_ignore = (
            self.ignore_limitations if ignore_limitations is None else ignore_limitations
        )
        effective_strict = self.strict if strict is None else strict
        schemas = self.fetch_schema(extra_schema_sql=schema_sql)
        catalog = self.get_catalog()
        plain_views, cur_schema = self._fetch_plain_views(
            extra_schema_sql=schema_sql,
            exclude_views=list(catalog.keys()),
        )
        status: Dict[str, str] = {}
        desired_names: Set[str] = set()

        all_specs = parse_view_definitions(
            view_sqls,
            known_tables={k.lower() for k in schemas},
            indexes=indexes,
            dialect=self.dialect,
            plain_views=plain_views,
            current_schema=cur_schema,
            schemas=schemas,
        )

        planned: List[Tuple[Any, MaterializedViewPlan, str]] = []
        for v_spec in all_specs:
            plan = self._compile_view(
                schemas,
                v_spec,
                accept=self._effective_accept(v_spec, catalog, accept_limitations),
                ignore=effective_ignore,
                strict=effective_strict,
                watermark_catalog_table=self.catalog_table if incremental_backfill else None,
                plain_views=plain_views,
                current_schema=cur_schema,
            )
            planned.append((v_spec, plan, self._compute_signature(plan, schemas)))

        extra_ddls_by_view = {
            plan.view_name: plan.readonly_trigger_ddls
            for _, plan, _ in planned
            if plan.readonly_trigger_ddls
        }
        trigger_drift = self._views_trigger_drift(catalog, extra_ddls_by_view=extra_ddls_by_view)

        # Refuse an unsafe replacement before applying anything, so a refused
        # request leaves every view as it was.
        for _, plan, sig in planned:
            existing = catalog.get(plan.view_name)
            if existing is not None and existing["signature_hash"] != sig:
                refusal = self._replacement_refusal(plan.view_name, existing, True, incremental_backfill)
                if refusal is not None:
                    raise refusal

        for v_spec, plan, sig in planned:
            v_name = plan.view_name
            desired_names.add(v_name)
            if v_name not in catalog:
                self._register_single_view_spec(
                    v_spec,
                    schemas=schemas,
                    populate=True,
                    incremental_backfill=incremental_backfill,
                    batch_size=batch_size,
                    on_progress=None,
                    force_rebuild=False,
                    effective_ignore=effective_ignore,
                    effective_strict=effective_strict,
                    compiled_plan=plan,
                )
                status[v_name] = "created"
            elif catalog[v_name]["signature_hash"] != sig:
                self._register_single_view_spec(
                    v_spec,
                    schemas=schemas,
                    populate=True,
                    incremental_backfill=incremental_backfill,
                    batch_size=batch_size,
                    on_progress=None,
                    force_rebuild=True,
                    effective_ignore=effective_ignore,
                    effective_strict=effective_strict,
                    compiled_plan=plan,
                )
                status[v_name] = "updated"
            elif (drift := self._trigger_drift_of(v_name, plan, trigger_drift)) is not None:
                # Same definition, but maintenance triggers are gone (e.g. a
                # failed bulk_changes() recovery), misplaced (PostgreSQL
                # partitions attached/detached later) or on a table renamed
                # away from the source: writes are not maintained exactly.
                status[v_name] = drift
            elif self._is_backfill_incomplete(catalog[v_name]):
                # Same definition, but a pk-range backfill is running elsewhere
                # or was interrupted: not "unchanged" (not complete).
                status[v_name] = "backfill_incomplete"
            else:
                status[v_name] = "unchanged"

        if prune_removed:
            for existing_name in list(catalog.keys()):
                if existing_name not in desired_names:
                    self.drop_view(existing_name)
                    status[existing_name] = "dropped"

        return status

    def _views_missing_triggers(
        self,
        catalog: Dict[str, Dict[str, Any]],
        extra_ddls_by_view: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> Set[str]:
        """Registered views whose maintenance triggers or functions are not
        exactly where and how they must be (see ``_views_trigger_drift``)."""
        return set(self._views_trigger_drift(catalog, extra_ddls_by_view=extra_ddls_by_view))

    def _pg_subscription_targets(self, tables: Iterable[str]) -> List[str]:
        """The given source tables that are logical-replication subscription
        targets on this PostgreSQL server (the table itself, any partition below
        it, or any partitioned ancestor appears in ``pg_subscription_rel``).

        The subscription apply worker fires only ROW-level triggers; matview's
        PostgreSQL maintenance triggers are statement-level, so replicated
        INSERT/UPDATE/DELETE would silently not be maintained. Returns the
        offending tables; raises UnsupportedMaterializedViewError when the
        catalog cannot be read (unknown is unsupported).
        """
        if self.dialect != Dialect.POSTGRES:
            return []
        found: List[str] = []
        errors: List[BaseException] = []
        with self._cursor() as cur:
            for table in sorted({str(t) for t in tables}, key=str.lower):
                lit = "'" + quote_sql_identifier(table, self.dialect, allow_qualified=True).replace("'", "''") + "'"
                rows = self._catalog_select(
                    cur,
                    f"WITH RECURSIVE __mv_down(relid) AS ("
                    f" SELECT pg_catalog.to_regclass({lit})::oid"
                    f" UNION ALL SELECT i.inhrelid FROM pg_catalog.pg_inherits i JOIN __mv_down ON i.inhparent = __mv_down.relid),"
                    f" __mv_up(relid) AS ("
                    f" SELECT pg_catalog.to_regclass({lit})::oid"
                    f" UNION ALL SELECT i.inhparent FROM pg_catalog.pg_inherits i JOIN __mv_up ON i.inhrelid = __mv_up.relid)"
                    f" SELECT count(*) FROM pg_catalog.pg_subscription_rel sr"
                    f" WHERE sr.srrelid IN (SELECT relid FROM __mv_down UNION SELECT relid FROM __mv_up)",
                    errors,
                )
                if rows is None:
                    # Unknown is unsupported: replicated changes to a subscription
                    # target would silently not be maintained, so a failed probe
                    # refuses instead of letting the view through.
                    raise UnsupportedMaterializedViewError(
                        f"cannot determine whether table '{table}' is a logical-replication subscription target "
                        f"(reading pg_subscription_rel failed: {errors[-1] if errors else 'no result'}); "
                        "views over subscription targets are unsupported, so the view is refused"
                    )
                if int(rows[0][0]) > 0:
                    found.append(table)
        return found

    def _refuse_subscription_targets(self, view_name: str, tables: Iterable[str]) -> None:
        targets = self._pg_subscription_targets(tables)
        if targets:
            raise UnsupportedMaterializedViewError(
                f"View '{view_name}' reads table(s) {', '.join(sorted(targets))} that are logical-replication "
                "subscription targets. The subscription apply worker fires only row-level triggers, while "
                "PostgreSQL maintenance triggers are statement-level, so replicated INSERT/UPDATE/DELETE would "
                "not be maintained and the view would silently go stale. Logical-replication subscribers are an "
                "unsupported configuration (no relaxed mode exists): maintain the view on the publisher, or "
                "materialize from a table that is not a subscription target."
            )

    _PG_IDENT_PAT = r'(?:"(?:""|[^"])+"|[A-Za-z_\x80-\uffff][A-Za-z0-9_$\x80-\uffff]*)'
    _PG_CREATE_TRIGGER_RE = re.compile(
        r'^\s*CREATE\s+TRIGGER\s+(' + _PG_IDENT_PAT + r')\s+'
        r'(AFTER|BEFORE|INSTEAD\s+OF)\s+'
        r'((?:INSERT|UPDATE|DELETE|TRUNCATE)(?:\s+OR\s+(?:INSERT|UPDATE|DELETE|TRUNCATE))*)\s+'
        r'ON\s+(' + _PG_IDENT_PAT + r'(?:\.' + _PG_IDENT_PAT + r')?)'
        r'(?:\s+REFERENCING\s+(.*?))?'
        r'\s+FOR\s+EACH\s+(ROW|STATEMENT)\s+EXECUTE\s+(?:FUNCTION|PROCEDURE)\s+'
        r'(' + _PG_IDENT_PAT + r')\s*\(\s*\)',
        flags=re.IGNORECASE | re.DOTALL,
    )
    _PG_CREATE_FUNCTION_HEADER_RE = re.compile(
        r'^\s*CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(' + _PG_IDENT_PAT + r')\s*\(([^)]*)\)',
        flags=re.IGNORECASE,
    )
    _PG_DOLLAR_BODY_RE = re.compile(
        r'\bAS\s+(\$[A-Za-z0-9_]*\$)(.*?)\1',
        flags=re.IGNORECASE | re.DOTALL,
    )
    _PG_RETURNS_RE = re.compile(
        r'\bRETURNS\s+([A-Za-z_][A-Za-z0-9_.\s\[\]]*?)(?=\s+(?:AS\b|LANGUAGE\b|IMMUTABLE\b|STABLE\b|VOLATILE\b|STRICT\b|CALLED\b|RETURNS\b|PARALLEL\b|SECURITY\b|SET\b|COST\b|ROWS\b|LEAKPROOF\b|NOT\b)|$)',
        flags=re.IGNORECASE,
    )
    _PG_TRIGGER_EVENT_BITS = {
        "INSERT": 4,
        "DELETE": 8,
        "UPDATE": 16,
        "TRUNCATE": 32,
    }

    @staticmethod
    def _pg_unquote_ident(ident: str) -> str:
        s = ident.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            return s[1:-1].replace('""', '"')
        return ascii_fold(s)

    @classmethod
    def _pg_parse_expected_functions(
        cls, ddls: Sequence[str]
    ) -> List[Tuple[str, Optional[str], Optional[str], str, bool, bool, bool]]:
        """Extract ``(proname, arg_type_or_none, ret_type_or_none, prosrc,
        requires_search_path, is_strict, is_immutable)`` from PostgreSQL
        ``CREATE [OR REPLACE] FUNCTION`` DDLs."""
        out: List[Tuple[str, Optional[str], Optional[str], str, bool, bool, bool]] = []
        for stmt in ddls:
            m_hdr = cls._PG_CREATE_FUNCTION_HEADER_RE.match(stmt)
            if m_hdr is None:
                continue
            m_body = cls._PG_DOLLAR_BODY_RE.search(stmt, pos=m_hdr.end())
            if m_body is None:
                continue
            fn_name = cls._pg_unquote_ident(m_hdr.group(1))
            args_raw = m_hdr.group(2).strip()
            arg_type: Optional[str] = None
            if args_raw:
                # Strip optional parameter mode (IN/OUT/INOUT/VARIADIC) and
                # leading parameter name while preserving multi-word types.
                parts = args_raw.split()
                if parts and parts[0].upper() in ("IN", "OUT", "INOUT", "VARIADIC"):
                    parts = parts[1:]
                if len(parts) >= 2 and parts[0].lower() not in (
                    "double",
                    "character",
                    "time",
                    "timestamp",
                    "bit",
                    "unsigned",
                ):
                    parts = parts[1:]
                arg_type = " ".join(parts).lower() if parts else None
            prosrc = m_body.group(2).replace("\r\n", "\n")
            outer_sql = stmt[m_hdr.end() : m_body.start()] + " " + stmt[m_body.end() :]
            m_ret = cls._PG_RETURNS_RE.search(outer_sql)
            ret_type = re.sub(r"\s+", " ", m_ret.group(1).strip().lower()) if m_ret else None
            requires_search_path = bool(
                re.search(r"\bSET\s+search_path\b", outer_sql, flags=re.IGNORECASE)
            )
            is_strict = bool(
                re.search(r"\b(?:STRICT|RETURNS\s+NULL\s+ON\s+NULL\s+INPUT)\b", outer_sql, flags=re.IGNORECASE)
            )
            is_immutable = bool(
                re.search(r"\bIMMUTABLE\b", outer_sql, flags=re.IGNORECASE)
            )
            out.append((fn_name, arg_type, ret_type, prosrc, requires_search_path, is_strict, is_immutable))
        return out

    @classmethod
    def _pg_parse_expected_triggers(
        cls, ddls: Sequence[str]
    ) -> List[Tuple[str, str, str, int, str, str]]:
        """Extract ``(tgname, table_ref, fn_name, tgtype, old_table, new_table)``
        from PostgreSQL ``CREATE TRIGGER`` DDLs."""
        out: List[Tuple[str, str, str, int, str, str]] = []
        for stmt in ddls:
            m = cls._PG_CREATE_TRIGGER_RE.match(stmt)
            if m is None:
                continue
            trg_name = cls._pg_unquote_ident(m.group(1))
            timing = re.sub(r"\s+", " ", m.group(2).strip().upper())
            events = [ev.strip().upper() for ev in re.split(r"\s+OR\s+", m.group(3).strip(), flags=re.IGNORECASE)]
            table_ref = m.group(4).strip()
            ref_clause = (m.group(5) or "").strip()
            level = m.group(6).strip().upper()
            fn_name = cls._pg_unquote_ident(m.group(7))
            tgtype = 0
            if level == "ROW":
                tgtype |= 1
            if timing == "BEFORE":
                tgtype |= 2
            elif timing == "INSTEAD OF":
                tgtype |= 64
            for ev in events:
                tgtype |= cls._PG_TRIGGER_EVENT_BITS.get(ev, 0)
            old_tbl = ""
            new_tbl = ""
            if ref_clause:
                m_old = re.search(
                    r"\bOLD\s+TABLE\s+(?:AS\s+)?(" + cls._PG_IDENT_PAT + r")",
                    ref_clause,
                    flags=re.IGNORECASE,
                )
                if m_old:
                    old_tbl = cls._pg_unquote_ident(m_old.group(1))
                m_new = re.search(
                    r"\bNEW\s+TABLE\s+(?:AS\s+)?(" + cls._PG_IDENT_PAT + r")",
                    ref_clause,
                    flags=re.IGNORECASE,
                )
                if m_new:
                    new_tbl = cls._pg_unquote_ident(m_new.group(1))
            out.append((trg_name, table_ref, fn_name, tgtype, old_tbl, new_tbl))
        return out

    @staticmethod
    def _pg_search_path_setting_is_valid(sp_raw: Optional[str], schema_name: str) -> bool:
        """Return True iff the ``search_path`` value extracted from
        ``pg_proc.proconfig`` is pinned: it names ``schema_name``, has no
        ``"$user"`` (expanded per writer) and lists ``pg_temp`` last and nowhere
        else (left out, or listed earlier, temporary objects are searched first)."""
        if sp_raw is None:
            return False
        sp_val = sp_raw.strip()
        if not sp_val:
            return False
        # Parse comma-separated schema entries respecting double-quoted identifiers.
        tokens: List[str] = []
        cur_tok: List[str] = []
        in_quote = False
        i = 0
        while i < len(sp_val):
            ch = sp_val[i]
            if ch == '"':
                if in_quote and i + 1 < len(sp_val) and sp_val[i + 1] == '"':
                    cur_tok.append('""')
                    i += 2
                    continue
                in_quote = not in_quote
                cur_tok.append(ch)
            elif ch == "," and not in_quote:
                tokens.append("".join(cur_tok).strip())
                cur_tok = []
            else:
                cur_tok.append(ch)
            i += 1
        tokens.append("".join(cur_tok).strip())
        parsed: List[str] = []
        for tok in tokens:
            if not tok:
                continue
            if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
                parsed.append(tok[1:-1].replace('""', '"'))
            else:
                parsed.append(tok.lower())
        first_temp = parsed.index("pg_temp") if "pg_temp" in parsed else -1
        return bool(parsed) and first_temp == len(parsed) - 1 and "$user" not in parsed and schema_name in parsed

    def _views_trigger_drift(
        self,
        catalog: Dict[str, Dict[str, Any]],
        extra_ddls_by_view: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> Dict[str, str]:
        """``{view: "triggers_missing" | "triggers_disabled" | "triggers_modified" | "triggers_out_of_order" | "triggers_orphaned" | "partitions_changed"}``
        for views whose maintenance triggers, functions, or PostgreSQL source
        partition sets drifted.

        "triggers_missing": a recorded trigger or helper function does not exist
        (PostgreSQL: on the source table or on one of its current partitions,
        e.g. one attached or created after registration). "triggers_disabled"
        (PostgreSQL): a source-table maintenance trigger is not ``ENABLE
        ALWAYS``: disabled, ``ENABLE REPLICA`` (not fired for ordinary
        sessions) or plain ``ENABLE`` (not fired under
        ``session_replication_role = replica``). "triggers_modified" (PostgreSQL): a maintenance or
        helper function's body, language, security mode, or ``search_path``
        configuration was modified out of band (e.g. ``CREATE OR REPLACE
        FUNCTION`` or ``ALTER FUNCTION ... RESET search_path``), or a trigger
        was altered to invoke a different function, event/timing, transition
        table, or ``WHEN`` predicate. "triggers_orphaned"
        (PostgreSQL): a maintenance trigger function also fires for a table
        that is no longer in the source's partition tree (a DETACHed
        partition, whose writes would still change the view).
        "partitions_changed" (PostgreSQL): a source table's live partition tree
        differs from the partition snapshot recorded in ``partitions_json``
        (e.g. ``DROP TABLE`` on a partition, ``DETACH`` followed by ``DROP``,
        partition rename, or bound change). Never ends a
        caller transaction (savepoint-protected reads); when the trigger list
        cannot be read nothing is reported.
        """
        if not catalog:
            return {}
        if self.dialect == Dialect.POSTGRES:
            # A user trigger writing another join source before the
            # statement-level maintenance is reconciled by the stage-3
            # multi-source bracket: nothing to report.
            return self._pg_trigger_drift(catalog, extra_ddls_by_view=extra_ddls_by_view)
        if self.dialect == Dialect.MYSQL:
            drift = self._mysql_trigger_drift(catalog, extra_ddls_by_view=extra_ddls_by_view)
            order_drift = self._join_source_order_drift(catalog)
            for v, st in order_drift.items():
                if v not in drift or drift[v] == "partitions_changed":
                    drift[v] = st
            return drift
        if self.dialect == Dialect.SQLITE:
            return self._sqlite_trigger_drift(catalog, extra_ddls_by_view=extra_ddls_by_view)
        return {}

    @staticmethod
    def _normalize_trigger_body_tokens(sql: str, dialect: Dialect) -> Tuple[Tuple[str, str], ...]:
        """Normalize a trigger body into a whitespace/comment-independent token
        sequence using sqlglot's tokenizer (never regex)."""
        sg_d = "mysql" if dialect == Dialect.MYSQL else "sqlite"
        try:
            toks = list(sqlglot.tokenize(sql, read=sg_d))
        except sqlglot.errors.SqlglotError:
            return (("RAW", sql.strip()),)
        while toks and toks[-1].token_type == SQLGlotTokenType.SEMICOLON:
            toks.pop()
        out: List[Tuple[str, str]] = []
        for tok in toks:
            tt = tok.token_type
            if tt == SQLGlotTokenType.STRING:
                out.append(("STR", tok.text))
            elif tt == SQLGlotTokenType.NUMBER:
                out.append(("NUM", tok.text))
            elif tt in (SQLGlotTokenType.VAR, SQLGlotTokenType.IDENTIFIER):
                ident = _strip_outer_ident_quotes(tok.text)
                if dialect != Dialect.MYSQL:
                    ident = ident.lower()
                out.append(("ID", ident))
            else:
                out.append((str(tt), tok.text.upper()))
        return tuple(out)

    @classmethod
    def _parse_trigger_ddl_meta(
        cls, ddl: str, dialect: Dialect
    ) -> Optional[Tuple[str, str, str, str, Tuple[Tuple[str, str], ...]]]:
        """Extract ``(name_low, timing_up, event_up, table_low, body_tokens)``
        from a SQLite or MySQL/MariaDB ``CREATE TRIGGER`` statement using
        sqlglot's tokenizer."""
        sg_d = "mysql" if dialect == Dialect.MYSQL else "sqlite"
        try:
            toks = list(sqlglot.tokenize(ddl, read=sg_d))
        except sqlglot.errors.SqlglotError:
            return None
        n = len(toks)
        i = 0

        def _up(idx: int) -> str:
            return toks[idx].text.upper() if idx < n else ""

        if i < n and _up(i) == "CREATE":
            i += 1
        if i < n and _up(i) in ("TEMP", "TEMPORARY"):
            i += 1
        if i >= n or _up(i) != "TRIGGER":
            return None
        i += 1
        if i + 2 < n and _up(i) == "IF" and _up(i + 1) == "NOT" and _up(i + 2) == "EXISTS":
            i += 3
        if i >= n:
            return None
        # Optional schema.trigger_name
        trg_name = _strip_outer_ident_quotes(toks[i].text).lower()
        i += 1
        if i + 1 < n and toks[i].token_type == SQLGlotTokenType.DOT:
            trg_name = _strip_outer_ident_quotes(toks[i + 1].text).lower()
            i += 2

        timing = "BEFORE" if dialect == Dialect.SQLITE else ""
        if i < n and _up(i) in ("BEFORE", "AFTER"):
            timing = _up(i)
            i += 1
        elif i + 1 < n and _up(i) == "INSTEAD" and _up(i + 1) == "OF":
            timing = "INSTEAD OF"
            i += 2

        if i >= n or _up(i) not in ("INSERT", "UPDATE", "DELETE"):
            return None
        event = _up(i)
        i += 1
        # Optional UPDATE OF col1, col2 ...
        while i < n and _up(i) != "ON":
            i += 1
        if i >= n or _up(i) != "ON":
            return None
        i += 1
        if i >= n:
            return None
        tbl_name = _strip_outer_ident_quotes(toks[i].text).lower()
        i += 1
        if i + 1 < n and toks[i].token_type == SQLGlotTokenType.DOT:
            tbl_name = _strip_outer_ident_quotes(toks[i + 1].text).lower()
            i += 2

        if i + 2 < n and _up(i) == "FOR" and _up(i + 1) == "EACH" and _up(i + 2) == "ROW":
            i += 3
        if dialect == Dialect.MYSQL and i + 1 < n and _up(i) in ("FOLLOWS", "PRECEDES"):
            i += 2
        if i >= n:
            return None
        body_sql = ddl[toks[i].start :]
        body_tokens = cls._normalize_trigger_body_tokens(body_sql, dialect)
        return trg_name, timing, event, tbl_name, body_tokens

    @staticmethod
    def _mysql_encode_innodb_ident(ident: str) -> str:
        """Encode a MySQL/MariaDB schema or table identifier using MySQL's
        ``tablename_to_filename`` scheme so it matches ``INNODB_TABLES.NAME``."""
        out: List[str] = []
        for ch in ident:
            o = ord(ch)
            if (0x30 <= o <= 0x39) or (0x41 <= o <= 0x5A) or (0x61 <= o <= 0x7A) or ch == "_":
                out.append(ch)
            elif o <= 0xFFFF:
                out.append(f"@{o:04x}")
            else:
                out.append(f"@{o:x}")
        return "".join(out)

    def _mysql_read_innodb_tables(
        self, cur: Any, db_name: str
    ) -> Optional[List[Tuple[str, int, int]]]:
        """Read InnoDB internal table/partition identities once per call if the
        caller has the ``PROCESS`` privilege; returns ``None`` if unreadable."""
        prefix_low = f"{self._mysql_encode_innodb_ident(db_name)}/".lower()
        for tbl_view in ("information_schema.INNODB_TABLES", "information_schema.INNODB_SYS_TABLES"):
            try:
                cur.execute(f"SELECT NAME, TABLE_ID, SPACE FROM {tbl_view}")
                raw_it = cur.fetchall() or []
                return [
                    (str(r[0]), int(r[1]), int(r[2]))
                    for r in raw_it
                    if r and r[0] and str(r[0]).lower().startswith(prefix_low)
                ]
            except Exception:
                continue
        return None

    def _mysql_snapshot_partitions(
        self,
        cur: Any,
        table_names: Sequence[str],
        *,
        db_name: Optional[str] = None,
        innodb_rows: Optional[List[Tuple[str, int, int]]] = None,
        innodb_loaded: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Capture per-source-table partition metadata (``information_schema.PARTITIONS``)
        and, for partitioned tables when the caller has ``PROCESS`` privilege, InnoDB
        partition identities (``TABLE_ID``, ``SPACE``) from ``INNODB_TABLES`` (MySQL 8+)
        or ``INNODB_SYS_TABLES`` (MariaDB).

        ``PARTITIONS`` detects ADD/DROP/REORGANIZE/REMOVE PARTITIONING;
        ``TABLE_ID``/``SPACE`` additionally detects TRUNCATE PARTITION and
        EXCHANGE PARTITION (and may also fire after data-preserving rebuilds such
        as OPTIMIZE/REBUILD PARTITION or ALTER ... ENGINE=InnoDB). Does not detect
        TRUNCATE TABLE on non-partitioned tables.
        """
        tables = sorted({str(t) for t in table_names if t}, key=lambda s: s.lower())
        if not tables:
            return {"tables": {}}
        if db_name is None:
            try:
                cur.execute("SELECT DATABASE()")
                db_row = cur.fetchone()
                db_name = str(db_row[0]) if db_row and db_row[0] else ""
            except Exception:
                return None
        if not db_name:
            return None

        snap_tables: Dict[str, Any] = {}
        warned_no_process = False
        for t in tables:
            t_low = t.lower()
            try:
                self._execute_param(
                    cur,
                    bound_sql(
                        "SELECT PARTITION_NAME, SUBPARTITION_NAME, PARTITION_ORDINAL_POSITION, "
                        "PARTITION_METHOD, PARTITION_EXPRESSION, PARTITION_DESCRIPTION "
                        "FROM information_schema.PARTITIONS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND LOWER(TABLE_NAME) = ",
                        Slot.NEXT,
                        " ORDER BY PARTITION_ORDINAL_POSITION, SUBPARTITION_ORDINAL_POSITION",
                    ),
                    (t_low,),
                )
                p_rows = cur.fetchall() or []
            except Exception:
                return None
            parts_list = [
                [
                    None if r[0] is None else str(r[0]),
                    None if r[1] is None else str(r[1]),
                    None if r[2] is None else int(r[2]),
                    None if r[3] is None else str(r[3]),
                    None if r[4] is None else str(r[4]),
                    None if r[5] is None else str(r[5]),
                ]
                for r in p_rows
            ]
            t_innodb: Optional[List[List[Any]]] = None
            is_partitioned = any(p[0] is not None for p in parts_list)
            if is_partitioned:
                if not innodb_loaded:
                    innodb_rows = self._mysql_read_innodb_tables(cur, db_name)
                    innodb_loaded = True
                if innodb_rows is None:
                    if not warned_no_process:
                        warned_no_process = True
                        warnings.warn(
                            "MySQL/MariaDB caller lacks PROCESS privilege to read "
                            "information_schema.INNODB_TABLES; TRUNCATE/EXCHANGE PARTITION "
                            "identity checks require GRANT PROCESS ON *.*.",
                            UserWarning,
                            stacklevel=3,
                        )
                else:
                    enc_db = self._mysql_encode_innodb_ident(db_name)
                    enc_t = self._mysql_encode_innodb_ident(t)
                    base_exact = f"{enc_db}/{enc_t}".lower()
                    base_part_p = f"{enc_db}/{enc_t}#p#".lower()
                    t_innodb = sorted(
                        [
                            [name.lower(), tid, space]
                            for name, tid, space in innodb_rows
                            if name.lower() == base_exact or name.lower().startswith(base_part_p)
                        ],
                        key=lambda item: item[0],
                    )
            snap_tables[t_low] = {"partitions": parts_list, "innodb": t_innodb}
        return {"tables": snap_tables}

    def _mysql_trigger_drift(
        self,
        catalog: Dict[str, Dict[str, Any]],
        extra_ddls_by_view: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> Dict[str, str]:
        """Verify MySQL/MariaDB maintenance triggers' presence, timing, event
        manipulation, and body against ``trigger_ddls_json``, plus source
        partition identities against ``partitions_json``."""
        with self._cursor() as cur:
            rows = self._catalog_select(
                cur,
                "SELECT trigger_name, action_timing, event_manipulation, "
                "action_statement FROM information_schema.triggers WHERE trigger_schema = DATABASE()",
            )
            if rows is None:
                return {}
            live: Dict[str, Tuple[str, str, Tuple[Tuple[str, str], ...]]] = {}
            for r in rows:
                if not r or not r[0]:
                    continue
                live[str(r[0]).lower()] = (
                    str(r[1] or "").upper(),
                    str(r[2] or "").upper(),
                    self._normalize_trigger_body_tokens(str(r[3] or ""), Dialect.MYSQL),
                )

            # Cache DATABASE() and INNODB_TABLES once across all views in the check.
            cached_db: Optional[str] = None
            cached_innodb: Optional[List[Tuple[str, int, int]]] = None
            innodb_loaded = False

            out: Dict[str, str] = {}
            for name, entry in catalog.items():
                expected_by_name: Dict[str, Tuple[str, str, Tuple[Tuple[str, str], ...]]] = {}
                all_ddls = list(entry.get("trigger_ddls") or [])
                if extra_ddls_by_view and name in extra_ddls_by_view:
                    all_ddls.extend(extra_ddls_by_view[name])
                for ddl in all_ddls:
                    parsed = self._parse_trigger_ddl_meta(str(ddl), Dialect.MYSQL)
                    if parsed is not None:
                        t_n, t_tim, t_ev, _t_tbl, t_body = parsed
                        expected_by_name[t_n] = (t_tim, t_ev, t_body)

                status: Optional[str] = None
                for t in entry.get("trigger_names") or []:
                    t_low = str(t).lower()
                    live_meta = live.get(t_low)
                    if live_meta is None:
                        status = "triggers_missing"
                        break
                    exp_meta = expected_by_name.get(t_low)
                    if exp_meta is not None:
                        exp_tim, exp_ev, exp_body = exp_meta
                        live_tim, live_ev, live_body = live_meta
                        if live_tim != exp_tim or live_ev != exp_ev or live_body != exp_body:
                            status = "triggers_modified"
                            break
                if status is not None:
                    out[name] = status
                    continue

                if entry.get("partitions_malformed"):
                    out[name] = "partitions_changed"
                    continue
                rec = entry.get("partitions")
                if isinstance(rec, str):
                    try:
                        rec = json.loads(rec)
                    except Exception:
                        out[name] = "partitions_changed"
                        continue
                if isinstance(rec, dict) and isinstance(rec.get("tables"), dict) and rec["tables"]:
                    if cached_db is None:
                        try:
                            cur.execute("SELECT DATABASE()")
                            db_row = cur.fetchone()
                            cached_db = str(db_row[0]) if db_row and db_row[0] else ""
                        except Exception:
                            cached_db = ""
                    needs_innodb = any(
                        isinstance(rv, dict) and (
                            rv.get("innodb") is not None
                            or any(isinstance(p, list) and p and p[0] is not None for p in (rv.get("partitions") or ()))
                        )
                        for rv in rec["tables"].values()
                    )
                    if needs_innodb and not innodb_loaded and cached_db:
                        cached_innodb = self._mysql_read_innodb_tables(cur, cached_db)
                        innodb_loaded = True
                    live_snap = self._mysql_snapshot_partitions(
                        cur,
                        list(rec["tables"].keys()),
                        db_name=cached_db,
                        innodb_rows=cached_innodb,
                        innodb_loaded=innodb_loaded,
                    )
                    if live_snap is None:
                        out[name] = "partitions_changed"
                        continue
                    for t_low, rec_info in rec["tables"].items():
                        live_info = live_snap["tables"].get(t_low)
                        if live_info is None or live_info["partitions"] != rec_info.get("partitions"):
                            out[name] = "partitions_changed"
                            break
                        rec_innodb = rec_info.get("innodb")
                        live_innodb = live_info["innodb"]
                        if (
                            rec_innodb is not None
                            and live_innodb is not None
                            and live_innodb != rec_innodb
                        ):
                            out[name] = "partitions_changed"
                            break
            return out

    def _sqlite_trigger_drift(
        self,
        catalog: Dict[str, Dict[str, Any]],
        extra_ddls_by_view: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> Dict[str, str]:
        """Verify SQLite maintenance triggers' presence and full normalized DDL
        (including timing, event, UPDATE OF column list, WHEN, and body) against
        ``trigger_ddls_json``, plus trigger-order drift."""
        with self._cursor() as cur:
            rows = self._catalog_select(
                cur, "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'"
            )
        if rows is None:
            return {}
        live: Dict[str, Tuple[str, str]] = {
            str(r[0]).lower(): (str(r[1] or "").lower(), str(r[2] or ""))
            for r in rows
            if r and r[0]
        }
        out: Dict[str, str] = {}
        for name, entry in catalog.items():
            expected_by_name: Dict[str, Tuple[str, Tuple[Tuple[str, str], ...]]] = {}
            all_ddls = list(entry.get("trigger_ddls") or [])
            if extra_ddls_by_view and name in extra_ddls_by_view:
                all_ddls.extend(extra_ddls_by_view[name])
            for ddl in all_ddls:
                parsed = self._parse_trigger_ddl_meta(str(ddl), Dialect.SQLITE)
                if parsed is not None:
                    t_n = parsed[0]
                    exp_tbl = parsed[3]
                    expected_by_name[t_n] = (exp_tbl, self._normalize_trigger_body_tokens(str(ddl), Dialect.SQLITE))

            expected_tables_lower = {exp_t for exp_t, _ in expected_by_name.values()}
            for t in entry.get("trigger_names") or []:
                t_low = str(t).lower()
                live_info = live.get(t_low)
                if live_info is None:
                    out[name] = "triggers_missing"
                    break
                live_tbl, live_sql = live_info
                exp_info = expected_by_name.get(t_low)
                if exp_info is not None:
                    exp_tbl, exp_tokens = exp_info
                    # If the trigger moved onto a renamed table outside the
                    # view's expected source tables, leave reporting to M3's
                    # _trigger_relation_mismatch (triggers_missing/orphaned).
                    # If it was recreated on a DIFFERENT expected source table
                    # (e.g. join over a and b where a's trigger was moved onto b),
                    # _trigger_relation_mismatch cannot detect it because both
                    # tables still carry other recorded triggers — flag it here.
                    if live_tbl != exp_tbl:
                        if live_tbl not in expected_tables_lower:
                            continue
                        out[name] = "triggers_modified"
                        break
                    live_tokens = self._normalize_trigger_body_tokens(live_sql, Dialect.SQLITE)
                    if live_tokens != exp_tokens:
                        out[name] = "triggers_modified"
                        break
        for name, status in self._sqlite_trigger_order_drift(catalog).items():
            out.setdefault(name, status)
        return out

    # Header of a SQLite trigger up to its body: timing (BEFORE when omitted)
    # and event.
    _SQLITE_TRIGGER_EVENT_RE = re.compile(
        r"\b(?:(BEFORE|AFTER|INSTEAD\s+OF)\s+)?(INSERT|UPDATE|DELETE)\b(?:\s+OF\b.*?)?\s+ON\s",
        flags=re.IGNORECASE | re.DOTALL,
    )
    _SQLITE_TRIGGER_WRITE_RE = re.compile(
        r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+"
        r'(?:(?:main|"main")\s*\.\s*)?("(?:""|[^"])+"|`(?:``|[^`])+`|\[[^\]]+\]|[^\s"`\]\(.;]+)',
        flags=re.IGNORECASE,
    )
    _SQLITE_RAISE_SKIP_RE = re.compile(r"\bRAISE\s*\(\s*(?:FAIL|IGNORE)\b", flags=re.IGNORECASE)

    def _sqlite_trigger_order_drift(self, catalog: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
        """``{view: "triggers_out_of_order"}``: a user ``AFTER`` trigger on a
        source table fires before the view's maintenance trigger for the same
        event and can break it.

        SQLite fires the triggers of one table and timing in descending
        ``sqlite_master`` rowid order (the most recently created first; the
        order survives reconnects and ``VACUUM``), so a user trigger created
        after registration runs first. It is reported when its body writes a
        table that has maintenance triggers (the view then sees changes out
        of order, e.g. an update of a row whose insert it has not seen yet,
        or the other join source before the delta it pairs with) or uses
        ``RAISE(FAIL)`` / ``RAISE(IGNORE)`` (the row is kept but the later
        maintenance trigger never runs), also through a chain of other
        triggers it sets off (a write to another table or to a view whose
        INSTEAD OF trigger writes a source; bounded depth). ``repair_view()``
        recreates the maintenance triggers, which makes them the newest.
        TEMP triggers (connection-local) and writes the SQL text does not
        show (application functions) are not seen.
        """
        with self._cursor() as cur:
            rows = self._catalog_select(cur, "SELECT rowid, name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'")
        if not rows:
            return {}
        maint_names = {
            str(t).lower() for entry in catalog.values() for t in entry.get("trigger_names") or []
        }

        def head_and_body(sql: str) -> Tuple[Optional[Tuple[str, str]], str]:
            m_begin = re.search(r"\bBEGIN\b", sql, flags=re.IGNORECASE)
            head = sql[: m_begin.start()] if m_begin else sql
            body = sql[m_begin.end():] if m_begin else ""
            m_ev = self._SQLITE_TRIGGER_EVENT_RE.search(head)
            if not m_ev:
                return None, body
            timing = re.sub(r"\s+", " ", (m_ev.group(1) or "BEFORE").upper())
            return (timing, m_ev.group(2).upper()), body

        maint: Dict[str, Tuple[int, str, str]] = {}  # name -> (rowid, table, event)
        user: List[Tuple[int, str, str, str]] = []  # (rowid, table, event, body)
        # Non-maintenance triggers (any timing, also INSTEAD OF on views) by
        # the table or view they are on: (written objects, uses RAISE(FAIL/IGNORE)).
        effects_on: Dict[str, List[Tuple[Set[str], bool]]] = {}
        for rowid, t_name, tbl, sql in rows:
            kind, body = head_and_body(str(sql or ""))
            if kind is None:
                continue
            timing, event = kind
            if str(t_name).lower() in maint_names:
                maint[str(t_name).lower()] = (int(rowid), str(tbl).lower(), event)
                continue
            writes = {_strip_outer_ident_quotes(m.group(1)).lower() for m in self._SQLITE_TRIGGER_WRITE_RE.finditer(body)}
            effects_on.setdefault(str(tbl).lower(), []).append(
                (writes, bool(self._SQLITE_RAISE_SKIP_RE.search(body))))
            if timing == "AFTER":
                user.append((int(rowid), str(tbl).lower(), event, body))
        source_tables = {tbl for _, tbl, _ in maint.values()}

        def reaches_source(body: str) -> bool:
            """The trigger body, or a trigger chain it starts (a write to
            another table or to a view whose INSTEAD OF trigger writes on),
            writes a source table or raises FAIL/IGNORE. Bounded depth."""
            if self._SQLITE_RAISE_SKIP_RE.search(body):
                return True
            frontier = {_strip_outer_ident_quotes(m.group(1)).lower() for m in self._SQLITE_TRIGGER_WRITE_RE.finditer(body)}
            seen: Set[str] = set()
            for _ in range(16):
                if frontier & source_tables:
                    return True
                seen |= frontier
                nxt: Set[str] = set()
                for obj in frontier:
                    for writes, raises in effects_on.get(obj, ()):
                        if raises:
                            return True
                        nxt |= writes
                frontier = nxt - seen
                if not frontier:
                    return False
            return True  # deeper than the bound: report rather than miss

        risky = [(rowid, tbl, event) for rowid, tbl, event, body in user if reaches_source(body)]
        out: Dict[str, str] = {}
        for name, entry in catalog.items():
            for t in entry.get("trigger_names") or []:
                info = maint.get(str(t).lower())
                if info is None:
                    continue
                m_rowid, m_tbl, m_event = info
                if any(r > m_rowid and tbl == m_tbl and ev == m_event for r, tbl, ev in risky):
                    out[name] = "triggers_out_of_order"
                    break
        return out

    _MYSQL_IDENT_PAT = r"(?:`(?:``|[^`])+`|[A-Za-z0-9_$]+)"
    _MYSQL_AFTER_TRIGGER_RE = re.compile(
        r"^\s*CREATE\s+TRIGGER\s+(" + _MYSQL_IDENT_PAT + r")\s+AFTER\s+(INSERT|UPDATE|DELETE)\s+ON\s+(" + _MYSQL_IDENT_PAT + r")\s+FOR\s+EACH\s+ROW\b",
        flags=re.IGNORECASE,
    )

    def _mysql_maintenance_trigger_first(self, cur: Any, stmt: str, own_names: Sequence[str]) -> str:
        """MySQL/MariaDB fire the triggers of one table, event and timing in
        ``ACTION_ORDER`` (creation order unless ``FOLLOWS``/``PRECEDES``).
        A maintenance ``AFTER`` trigger must run before any existing user
        trigger: one that writes another source of a join view first makes
        the view count that change twice. Place it before the first existing
        trigger with ``PRECEDES`` (user triggers created later run after it
        unless they ask to precede it, which the drift check reports)."""
        if self.dialect != Dialect.MYSQL:
            return stmt
        m = self._MYSQL_AFTER_TRIGGER_RE.match(stmt)
        if not m:
            return stmt
        table = _strip_outer_ident_quotes(m.group(3))
        own = {str(n).lower() for n in own_names}
        self._execute_param(
            cur,
            bound_sql(
                "SELECT trigger_name FROM information_schema.triggers WHERE trigger_schema = DATABASE() "
                "AND event_object_table = ", Slot.NEXT, " AND event_manipulation = ", Slot.NEXT, " AND action_timing = 'AFTER' "
                "ORDER BY action_order"
            ),
            (table, m.group(2).upper()),
        )
        first = next((str(r[0]) for r in cur.fetchall() or [] if str(r[0]).lower() not in own), None)
        if first is None:
            return stmt
        q = "`" + first.replace("`", "``") + "`"
        return stmt[: m.end()] + f" PRECEDES {q}" + stmt[m.end():]

    # A write to a table in a procedural body (PL/pgSQL, MySQL trigger body).
    _BODY_WRITE_RE = re.compile(
        r"\b(?:INSERT(?:\s+(?:IGNORE|OR\s+\w+))?\s+INTO|REPLACE\s+INTO|MERGE\s+INTO|"
        r"UPDATE(?:\s+(?:IGNORE|OR\s+\w+))?|DELETE\s+FROM)\s+"
        r'(?:(?:"(?:""|[^"])+"|`(?:``|[^`])+`|\w+)\s*\.\s*)?("(?:""|[^"])+"|`(?:``|[^`])+`|\w+)',
        flags=re.IGNORECASE,
    )

    def _join_source_order_drift(self, catalog: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
        """``{view: "triggers_out_of_order"}`` (MySQL/MariaDB): a user trigger
        on a source of a multi-source view fires before the view's
        maintenance trigger for the same event (``ACTION_ORDER``; registration
        places maintenance triggers first, so only a later ``PRECEDES`` does
        this) and writes another source of that view directly in its body.
        That source's maintenance then joins its change with the
        not-yet-maintained row, and the first source's maintenance joins the
        row with the change again: the pair is counted twice. Re-register the
        view to fix (``repair_view()`` only repopulates). Writes in functions
        or procedures the trigger calls are not seen.
        """
        if self.dialect != Dialect.MYSQL:
            return {}
        with self._cursor() as cur:
            rows = self._catalog_select(
                cur,
                "SELECT trigger_name, event_object_table, event_manipulation, action_timing, action_order, "
                "action_statement FROM information_schema.triggers WHERE trigger_schema = DATABASE()",
            )
        if not rows:
            return {}
        ev_bit = {"INSERT": 4, "DELETE": 8, "UPDATE": 16}
        # (name, table, event bit, ACTION_ORDER, body, is AFTER)
        trigs: List[Tuple[str, str, int, int, str, bool]] = [
            (str(name), str(tbl).lower(), ev_bit.get(str(event).upper(), 0), int(order or 0), str(body or ""),
             str(timing).upper() == "AFTER")
            for name, tbl, event, timing, order, body in rows
        ]
        maint_names = {str(t).lower() for e in catalog.values() for t in e.get("trigger_names") or []}
        out: Dict[str, str] = {}
        for vname, entry in catalog.items():
            own = {str(t).lower() for t in entry.get("trigger_names") or []}
            mine = [tr for tr in trigs if tr[0].lower() in own and tr[5]]
            sources = {m[1] for m in mine}
            if len(sources) < 2:
                continue
            for n, tname, evs, order, body, after in trigs:
                if n.lower() in maint_names or not after:
                    continue
                writes = {_strip_outer_ident_quotes(m.group(1)).lower() for m in self._BODY_WRITE_RE.finditer(body)}
                if not (writes & (sources - {tname})):
                    continue
                if any(m_t == tname and (m_ev & evs) and order < m_order for _, m_t, m_ev, m_order, _, _ in mine):
                    out[vname] = "triggers_out_of_order"
                    break
        return out

    def _pg_resolve_catalog_schema_meta(
        self, cur: Any
    ) -> Tuple[Optional[int], Optional[str], Optional[str]]:
        """Return ``(schema_oid, schema_name, current_user)`` for the catalog's schema."""
        lit_cat = "'" + self.catalog_table.replace("'", "''") + "'"
        meta_rows = self._catalog_select(
            cur,
            "SELECT c.relnamespace, n.nspname, current_user"
            " FROM pg_catalog.pg_class c"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            f" WHERE c.oid = pg_catalog.to_regclass({lit_cat})::oid",
        )
        if not meta_rows:
            meta_rows = self._catalog_select(
                cur,
                "SELECT n.oid, n.nspname, current_user"
                " FROM pg_catalog.pg_namespace n"
                " WHERE n.nspname = pg_catalog.current_schema()",
            )
        if meta_rows:
            return int(meta_rows[0][0]), str(meta_rows[0][1]), str(meta_rows[0][2])
        return None, None, None

    def _pg_query_table_partitions(
        self,
        cur: Any,
        table_ref: str,
        expected_schema_name: Optional[str],
    ) -> Optional[Tuple[bool, List[List[str]]]]:
        """Query the full recursive partition tree of PostgreSQL ``table_ref``
        (a valid PostgreSQL SQL table reference, preserving any schema qualifier
        and identifier quoting) using OID-independent
        ``[schema_key, relname, partbound]`` triples.

        Returns ``None`` if the metadata query could not run (e.g. non-PG mock),
        ``(False, [])`` if ``to_regclass`` cannot resolve ``table_ref``, or
        ``(True, sorted_partitions)`` when the table exists."""
        lit_reg = "'" + table_ref.replace("'", "''") + "'"
        rows = self._catalog_select(
            cur,
            f"WITH RECURSIVE __mv_root(relid) AS ("
            f" SELECT pg_catalog.to_regclass({lit_reg})::oid"
            f"), __mv_tree(relid, depth) AS ("
            f" SELECT relid, 0 FROM __mv_root WHERE relid IS NOT NULL"
            f" UNION"
            f" SELECT i.inhrelid, __mv_tree.depth + 1"
            f" FROM pg_catalog.pg_inherits i"
            f" JOIN __mv_tree ON i.inhparent = __mv_tree.relid"
            f") SELECT"
            f" (SELECT relid IS NOT NULL FROM __mv_root),"
            f" n.nspname,"
            f" c.relname,"
            f" COALESCE(pg_catalog.pg_get_expr(c.relpartbound, c.oid), '')"
            f" FROM __mv_root r"
            f" LEFT JOIN __mv_tree t ON t.depth > 0"
            f" LEFT JOIN pg_catalog.pg_class c ON c.oid = t.relid"
            f" LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            f" ORDER BY 2 NULLS FIRST, 3 NULLS FIRST, 4 NULLS FIRST",
        )
        if rows is None:
            return None
        if not rows or not bool(rows[0][0]):
            return (False, [])
        parts: List[List[str]] = []
        seen_parts: Set[Tuple[str, str, str]] = set()
        for _, nsp, rel, bound in rows:
            if rel is None:
                continue
            nsp_s = str(nsp or "")
            schema_key = "" if (expected_schema_name and nsp_s == expected_schema_name) else nsp_s
            triple = (schema_key, str(rel), str(bound or ""))
            if triple not in seen_parts:
                seen_parts.add(triple)
                parts.append(list(triple))
        parts.sort()
        return (True, parts)

    def _pg_snapshot_partitions(
        self,
        cur: Any,
        table_refs: Sequence[str],
        expected_schema_name: Optional[str] = None,
    ) -> Optional[Dict[str, List[List[str]]]]:
        """Capture an OID-independent snapshot of each referenced source table's
        partition tree on PostgreSQL. Returns ``None`` if catalog queries fail
        or any referenced source table cannot be resolved (never silently omits
        an unresolved table into an incomplete snapshot)."""
        if not callable(getattr(cur, "fetchall", None)):
            return None
        if expected_schema_name is None:
            _, expected_schema_name, _ = self._pg_resolve_catalog_schema_meta(cur)
        unique_tables = sorted({str(t).strip() for t in table_refs if str(t).strip()})
        snapshot: Dict[str, List[List[str]]] = {}
        for tbl in unique_tables:
            res = self._pg_query_table_partitions(cur, tbl, expected_schema_name)
            if res is None:
                return None
            exists, parts = res
            if not exists:
                return None
            snapshot[tbl] = parts
        return snapshot

    def _pg_trigger_drift(
        self,
        catalog: Dict[str, Dict[str, Any]],
        extra_ddls_by_view: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> Dict[str, str]:
        # Priority: missing > disabled > modified > orphaned > partitions_changed.
        _RANK = {
            "partitions_changed": 1,
            "triggers_orphaned": 2,
            "triggers_modified": 3,
            "triggers_disabled": 4,
            "triggers_missing": 5,
        }

        def _merge(cur_status: Optional[str], candidate: str) -> str:
            if cur_status is None or _RANK[candidate] > _RANK[cur_status]:
                return candidate
            return cur_status

        out: Dict[str, str] = {}
        with self._cursor() as cur:
            # Resolve the catalog's own schema (and current_user) once so we
            # reject cross-schema decoy functions and validate "$user" strictly
            # against current_user.
            expected_schema_oid, expected_schema_name, _current_user = (
                self._pg_resolve_catalog_schema_meta(cur)
            )

            for name, entry in catalog.items():
                status: Optional[str] = None
                all_ddls: List[str] = list(entry.get("trigger_ddls") or [])
                if extra_ddls_by_view and name in extra_ddls_by_view:
                    all_ddls.extend(extra_ddls_by_view[name])
                expected_fns = self._pg_parse_expected_functions(all_ddls)
                expected_fn_map: Dict[
                    Tuple[str, Optional[str]], Tuple[Optional[str], str, bool, bool, bool]
                ] = {
                    (fn_name, arg_type): (ret_type, prosrc, req_sp, is_strict, is_imm)
                    for fn_name, arg_type, ret_type, prosrc, req_sp, is_strict, is_imm in expected_fns
                }
                expected_triggers = self._pg_parse_expected_triggers(all_ddls)
                checked_trig_names: Set[str] = set()
                verified_trigger_fn_names: Set[str] = set()

                for trg, table, exp_fn, exp_tgtype, exp_old, exp_new in expected_triggers:
                    checked_trig_names.add(trg)
                    lit_t = "'" + table.replace("'", "''") + "'"
                    lit_n = "'" + trg.replace("'", "''") + "'"
                    enabled_mode = "O" if exp_tgtype & 64 else "A"  # tgtype bit 64: INSTEAD OF
                    rows = self._catalog_select(
                        cur,
                        f"WITH RECURSIVE __mv_tree(relid) AS ("
                        f" SELECT pg_catalog.to_regclass({lit_t})::oid"
                        f" UNION ALL SELECT i.inhrelid FROM pg_catalog.pg_inherits i"
                        f" JOIN __mv_tree ON i.inhparent = __mv_tree.relid),"
                        f" __mv_fn AS (SELECT t.tgfoid FROM pg_catalog.pg_trigger t"
                        f" WHERE t.tgrelid = pg_catalog.to_regclass({lit_t})::oid"
                        f"  AND NOT t.tgisinternal AND t.tgname = {lit_n})"
                        f" SELECT"
                        f" (SELECT count(*) FROM __mv_tree WHERE __mv_tree.relid IS NULL OR NOT EXISTS ("
                        f"  SELECT 1 FROM pg_catalog.pg_trigger t WHERE t.tgrelid = __mv_tree.relid"
                        f"  AND NOT t.tgisinternal AND t.tgname = {lit_n})),"
                        f" (SELECT count(*) FROM pg_catalog.pg_trigger t WHERE t.tgfoid IN (SELECT tgfoid FROM __mv_fn)"
                        f"  AND NOT t.tgisinternal"
                        f"  AND t.tgrelid NOT IN (SELECT relid FROM __mv_tree WHERE relid IS NOT NULL)),"
                        # Source-table maintenance triggers must be ENABLE ALWAYS
                        # ('A') to also fire under session_replication_role =
                        # replica; ordinary ENABLE ('O') is insufficient, and
                        # DISABLE ('D') / ENABLE REPLICA ('R') do not fire for
                        # ordinary sessions at all. The read-only INSTEAD OF
                        # triggers on the reader view stay ordinary ('O').
                        f" (SELECT count(*) FROM pg_catalog.pg_trigger t JOIN __mv_tree ON t.tgrelid = __mv_tree.relid"
                        f"  WHERE NOT t.tgisinternal AND t.tgname = {lit_n} AND t.tgenabled NOT IN ('{enabled_mode}'))",
                    )
                    if rows is None:
                        continue
                    missing, orphaned, disabled = int(rows[0][0]), int(rows[0][1]), int(rows[0][2])
                    if missing:
                        status = _merge(status, "triggers_missing")
                        break
                    if disabled:
                        status = _merge(status, "triggers_disabled")
                    if orphaned:
                        status = _merge(status, "triggers_orphaned")

                    # Verify live trigger definition (tgtype, transition tables, no WHEN qual,
                    # no UPDATE OF column filter, no extra trigger args or constraint trigger)
                    # and the target function's schema/visibility, identity, return type, kind,
                    # body, language, security mode, and search_path across every relation in
                    # the partition tree (OID-independent, so pg_dump/restore remains "ok").
                    fn_rows = self._catalog_select(
                        cur,
                        f"WITH RECURSIVE __mv_tree(relid) AS ("
                        f" SELECT pg_catalog.to_regclass({lit_t})::oid"
                        f" UNION ALL SELECT i.inhrelid FROM pg_catalog.pg_inherits i"
                        f" JOIN __mv_tree ON i.inhparent = __mv_tree.relid)"
                        f" SELECT t.tgtype, COALESCE(t.tgoldtable, ''), COALESCE(t.tgnewtable, ''),"
                        f"  t.tgqual IS NOT NULL,"
                        f"  pg_catalog.cardinality(t.tgattr::pg_catalog.int2[]) > 0,"
                        f"  t.tgnargs <> 0, t.tgconstraint <> 0,"
                        f"  p.proname, p.prosrc,"
                        f"  (SELECT pg_catalog.substr(cfg, 13) FROM pg_catalog.unnest(p.proconfig) AS cfg"
                        f"   WHERE cfg LIKE 'search_path=%' LIMIT 1),"
                        f"  l.lanname, p.prosecdef, p.prokind,"
                        f"  p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype,"
                        f"  p.pronamespace, n.nspname, pg_catalog.pg_function_is_visible(p.oid)"
                        f" FROM pg_catalog.pg_trigger t"
                        f" JOIN __mv_tree ON t.tgrelid = __mv_tree.relid"
                        f" JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid"
                        f" JOIN pg_catalog.pg_language l ON l.oid = p.prolang"
                        f" JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace"
                        f" WHERE NOT t.tgisinternal AND t.tgname = {lit_n}",
                    )
                    if fn_rows is None:
                        continue
                    if not fn_rows:
                        status = _merge(status, "triggers_missing")
                        break
                    exp_fn_spec = expected_fn_map.get((exp_fn, None))
                    all_rows_match_fn = True
                    for (
                        live_tgtype,
                        live_old,
                        live_new,
                        has_qual,
                        has_col_filter,
                        has_args,
                        is_constraint,
                        live_proname,
                        live_prosrc,
                        live_sp_raw,
                        live_lang,
                        live_secdef,
                        live_prokind,
                        live_ret_is_trigger,
                        live_nspoid,
                        live_schema,
                        live_visible,
                    ) in fn_rows:
                        if (
                            int(live_tgtype) != exp_tgtype
                            or str(live_old or "") != exp_old
                            or str(live_new or "") != exp_new
                            or bool(has_qual)
                            or bool(has_col_filter)
                            or bool(has_args)
                            or bool(is_constraint)
                            or str(live_proname) != exp_fn
                            or not bool(live_visible)
                            or (
                                expected_schema_oid is not None
                                and int(live_nspoid) != expected_schema_oid
                            )
                        ):
                            status = _merge(status, "triggers_modified")
                            all_rows_match_fn = False
                            break
                        if exp_fn_spec is not None:
                            _, exp_src, req_sp, _, _ = exp_fn_spec
                            norm_live_src = str(live_prosrc or "").replace("\r\n", "\n")
                            sp_schema = expected_schema_name or str(live_schema or "")
                            if (
                                norm_live_src != exp_src
                                or str(live_lang or "").lower() != "plpgsql"
                                or bool(live_secdef)
                                or str(live_prokind or "") != "f"
                                or not bool(live_ret_is_trigger)
                                or (
                                    req_sp
                                    and not self._pg_search_path_setting_is_valid(
                                        None if live_sp_raw is None else str(live_sp_raw),
                                        sp_schema,
                                    )
                                )
                            ):
                                status = _merge(status, "triggers_modified")
                                all_rows_match_fn = False
                                break
                    if all_rows_match_fn and exp_fn_spec is not None:
                        verified_trigger_fn_names.add(exp_fn)

                if status != "triggers_missing":
                    # Verify non-trigger helper functions (e.g. Stage 3 reconcile
                    # functions and __matview_key_*(anyelement)) by visible signature,
                    # schema, kind, return type, volatility, strictness, and body,
                    # OID-independently.
                    for (
                        fn_name,
                        arg_type,
                        exp_ret_type,
                        exp_src,
                        req_sp,
                        exp_strict,
                        exp_immutable,
                    ) in expected_fns:
                        if arg_type is None and fn_name in verified_trigger_fn_names:
                            continue
                        lit_fn = "'" + fn_name.replace("'", "''") + "'"
                        if arg_type is None:
                            sig_pred = "p.pronargs = 0"
                        else:
                            lit_arg = "'" + arg_type.replace("'", "''") + "'"
                            sig_pred = (
                                f"p.pronargs = 1 AND p.proargtypes[0] = pg_catalog.to_regtype({lit_arg})"
                            )
                        if exp_ret_type:
                            lit_ret = "'" + exp_ret_type.replace("'", "''") + "'"
                            ret_sel = f"COALESCE(p.prorettype = pg_catalog.to_regtype({lit_ret}), false)"
                        else:
                            ret_sel = "true"
                        h_rows = self._catalog_select(
                            cur,
                            f"SELECT p.prosrc,"
                            f"  (SELECT pg_catalog.substr(cfg, 13) FROM pg_catalog.unnest(p.proconfig) AS cfg"
                            f"   WHERE cfg LIKE 'search_path=%' LIMIT 1),"
                            f"  l.lanname, p.prosecdef, p.proisstrict, p.prokind,"
                            f"  p.provolatile, {ret_sel}, p.pronamespace, n.nspname"
                            f" FROM pg_catalog.pg_proc p"
                            f" JOIN pg_catalog.pg_language l ON l.oid = p.prolang"
                            f" JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace"
                            f" WHERE p.proname = {lit_fn} AND {sig_pred}"
                            f"  AND pg_catalog.pg_function_is_visible(p.oid)",
                        )
                        if h_rows is None:
                            continue
                        if not h_rows:
                            status = _merge(status, "triggers_missing")
                            break
                        (
                            live_src,
                            live_sp_raw,
                            live_lang,
                            live_secdef,
                            live_strict,
                            live_prokind,
                            live_volatile,
                            live_ret_ok,
                            live_nspoid,
                            live_schema,
                        ) = h_rows[0]
                        sp_schema = expected_schema_name or str(live_schema or "")
                        if (
                            str(live_src or "").replace("\r\n", "\n") != exp_src
                            or str(live_lang or "").lower() != "plpgsql"
                            or bool(live_secdef)
                            or str(live_prokind or "") != "f"
                            or not bool(live_ret_ok)
                            or (exp_strict and not bool(live_strict))
                            or (exp_immutable and str(live_volatile or "") != "i")
                            or (
                                expected_schema_oid is not None
                                and int(live_nspoid) != expected_schema_oid
                            )
                            or (
                                req_sp
                                and not self._pg_search_path_setting_is_valid(
                                    None if live_sp_raw is None else str(live_sp_raw),
                                    sp_schema,
                                )
                            )
                        ):
                            status = _merge(status, "triggers_modified")

                if status is None:
                    # Read-only/other triggers recorded by name only (when extra_ddls_by_view
                    # was not provided).
                    names = [
                        t
                        for t in (entry.get("trigger_names") or [])
                        if self._pg_unquote_ident(str(t)) not in checked_trig_names
                    ]
                    if names:
                        lits = ", ".join("'" + t.lower().replace("'", "''") + "'" for t in names)
                        rows = self._catalog_select(
                            cur,
                            f"SELECT count(DISTINCT lower(tgname)) FROM pg_catalog.pg_trigger"
                            f" WHERE NOT tgisinternal AND lower(tgname) IN ({lits})",
                        )
                        if rows is not None and int(rows[0][0]) < len({n.lower() for n in names}):
                            status = "triggers_missing"
                if status is None:
                    # Detect out-of-band PostgreSQL partition drops / replacements
                    # (e.g. DROP TABLE on a partition, DETACH + DROP, or bound changes)
                    # by comparing each source table's live OID-independent partition
                    # tree against the snapshot persisted in partitions_json.
                    if entry.get("partitions_malformed"):
                        status = _merge(status, "partitions_changed")
                    elif isinstance(entry.get("partitions"), dict):
                        if not entry["partitions"] and (
                            expected_triggers
                            or entry.get("trigger_ddls")
                            or entry.get("trigger_names")
                        ):
                            status = _merge(status, "partitions_changed")
                        else:
                            for src_tbl, recorded_parts in entry["partitions"].items():
                                part_res = self._pg_query_table_partitions(
                                    cur, src_tbl, expected_schema_name
                                )
                                if part_res is None:
                                    continue
                                tbl_exists, live_parts = part_res
                                if not tbl_exists or live_parts != recorded_parts:
                                    status = _merge(status, "partitions_changed")
                                    break
                if status:
                    out[name] = status
        return out

    @staticmethod
    def _sqlite_guard_header(trigger_sql: str) -> Optional[Tuple[str, str, Optional[Set[str]]]]:
        """``(name, table, OF columns or None)`` of a SQLite ``BEFORE UPDATE`` trigger (None: any column),
        read from its tokens; None for any other trigger."""
        words = [(t.text, t.text.upper()) for t in sqlglot.Dialect.get_or_raise("sqlite").tokenize(trigger_sql)]
        upper = [w[1] for w in words]
        for i in range(1, len(upper) - 1):
            if upper[i] != "BEFORE" or upper[i + 1] != "UPDATE":
                continue
            j = i + 2
            columns: Optional[Set[str]] = None
            if j < len(upper) and upper[j] == "OF":
                columns = set()
                j += 1
                while j < len(upper) and upper[j] != "ON":
                    if upper[j] != ",":
                        columns.add(words[j][0].lower())
                    j += 1
            if j + 1 >= len(upper) or upper[j] != "ON":
                return None
            return words[i - 1][0], words[j + 1][0], columns
        return None

    def _sqlite_unique_index_added(self, plan: MaterializedViewPlan, schemas: Dict[str, TableSchema]) -> List[str]:
        """Source tables of the SQLite view whose installed ``BEFORE UPDATE`` writer guard does not name a column
        of a unique index that the table has now: the index was added after registration, so an
        ``UPDATE OR REPLACE`` of that column from an unconfigured connection is not rejected until the view is
        repaired (``repair_view()``, or ``apply_schema_ddl()`` which creates the index and repairs in one step)."""
        from .dialects.emitters import DialectEmitMixin

        if self.dialect != Dialect.SQLITE:
            return []
        with self._cursor() as cur:
            rows = self._catalog_select(cur, "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
        live = {str(name).lower(): str(sql) for name, sql in rows or [] if sql}
        tables: List[str] = []
        for ddl in plan.trigger_ddls:
            expected = self._sqlite_guard_header(ddl)
            if expected is None:
                continue
            name, table, _ = expected
            installed_sql = live.get(name.lower())
            installed = self._sqlite_guard_header(installed_sql) if installed_sql else None
            ts = schemas.get(table) or schemas.get(table.lower())
            if installed is None or installed[2] is None or ts is None:
                continue  # no installed guard, or it fires on every UPDATE
            unique_columns = {
                column.lower()
                for index in ts.indexes
                if index.unique
                for entry in index.columns
                for column in DialectEmitMixin._sqlite_index_entry_columns(entry, ts)
            }
            if unique_columns - installed[2]:
                tables.append(table)
        return tables

    @_manager_read_operation
    def check_schema_drift(self) -> Dict[str, str]:
        """
        Inspects all registered views in `__matview_catalog` against the current live base
        table schemas and returns `{view_name: "ok" | "drifted" | "invalid" |
        "backfill_incomplete" | "triggers_missing" | "triggers_disabled" |
        "triggers_modified" | "triggers_out_of_order" | "triggers_orphaned" |
        "partitions_changed" | "unique_index_added"}`;
        "unique_index_added" (SQLite) means a unique index was added to a source table after
        registration: the view is drifted and, until `repair_view()` (or `apply_schema_ddl()`, which
        creates the index and repairs in one step), its UPDATE writer guard does not cover the new
        unique columns, so `UPDATE OR REPLACE` from an unconfigured connection is not rejected;
        "backfill_incomplete" (definition current, but a pk-range backfill is
        running elsewhere or was interrupted) is never "ok"; "triggers_missing"
        means maintenance triggers or helper functions recorded for the view do
        not exist, also on a PostgreSQL partition attached or created later
        (writes are not maintained); "triggers_disabled" means a PostgreSQL
        maintenance trigger is not ENABLE ALWAYS: disabled or ENABLE REPLICA
        (writes are not maintained) or plain ENABLE (writes under
        `session_replication_role = replica` are not maintained;
        `pg_restore --disable-triggers` leaves triggers in this state);
        "triggers_modified" means a PostgreSQL maintenance/helper function body,
        `search_path`, or trigger definition was modified out of band (e.g.
        `CREATE OR REPLACE FUNCTION` or `ALTER FUNCTION ... RESET search_path`);
        "triggers_out_of_order" means a SQLite user trigger created after
        registration fires before a maintenance trigger and writes a source
        table or uses RAISE(FAIL/IGNORE) (see `_sqlite_trigger_order_drift`),
        or a MySQL/MariaDB `PRECEDES` user trigger writes another join source
        first; "triggers_orphaned" means a PostgreSQL maintenance trigger
        is on a table outside the source's partition tree, e.g. a DETACHed
        partition (its writes still change the view, and its rows are still in
        the view); "invalid" is also reported for a PostgreSQL view whose source is
        (or became) a logical-replication subscription target: replicated row changes
        are not maintained and no repair exists (unsupported configuration,
        `repair_view()` refuses); "partitions_changed" means a PostgreSQL source table's
        partition tree changed out of band (e.g. `DROP TABLE` on a partition,
        `DETACH` followed by `DROP`, or a partition rename/bound change; rows
        of a dropped partition remain in the view until repaired). Repair any
        trigger/function/partition drift with `repair_view()`, which rebuilds
        the view.
        """
        schemas = self.fetch_schema()
        catalog = self.get_catalog()
        plain_views, cur_schema = self._fetch_plain_views(exclude_views=list(catalog.keys()))
        plans_by_view: Dict[str, MaterializedViewPlan] = {}
        invalid_views: Set[str] = set()
        for v_name, entry in catalog.items():
            try:
                plans_by_view[v_name] = self._stored_plan(
                    schemas, entry, plain_views=plain_views, current_schema=cur_schema
                )
            except Exception:
                invalid_views.add(v_name)
        extra_ddls_by_view = {
            v_name: plan.readonly_trigger_ddls
            for v_name, plan in plans_by_view.items()
            if plan.readonly_trigger_ddls
        }
        valid_catalog = {k: v for k, v in catalog.items() if k not in invalid_views}
        trigger_drift = self._views_trigger_drift(
            valid_catalog, extra_ddls_by_view=extra_ddls_by_view
        )
        report: Dict[str, str] = {}
        for v_name, entry in catalog.items():
            if v_name in invalid_views:
                report[v_name] = "invalid"
                continue
            plan = plans_by_view[v_name]
            try:
                sig = self._compute_signature(plan, schemas)
                if sig != entry["signature_hash"]:
                    report[v_name] = "unique_index_added" if self._sqlite_unique_index_added(plan, schemas) else "drifted"
                elif (drift := self._trigger_drift_of(v_name, plan, trigger_drift)) is not None:
                    report[v_name] = drift
                elif self._is_backfill_incomplete(entry):
                    report[v_name] = "backfill_incomplete"
                else:
                    report[v_name] = "ok"
            except Exception:
                report[v_name] = "invalid"
        return report

    @_manager_owned_operation("repair_view")
    def repair_view(
        self,
        view_name: Optional[str] = None,
        rebuild_on_schema_drift: bool = True,
    ) -> Dict[str, str]:
        """
        Reconciles and repairs one or all registered materialized views,
        eliminating any floating-point accumulation drift or out-of-band base table DDL changes.
        Returns `{view_name: "repaired" | "rebuilt"}` ("rebuilt" also when
        maintenance triggers were missing). Each view is repaired
        in its own transaction (no all-view atomicity). Views are recompiled
        and rebuilt under exactly the limitation codes stored with them
        (never a blanket override); a view refused under them raises
        EngineLimitationError.

        A "repaired" view is repopulated in one transaction that also takes
        over the pk-range backfill watermark (records it as complete), so an
        interrupted or still-running incremental backfill stops at its next
        batch without folding more.

        Concurrent writers to the view's base tables:
        - PostgreSQL:
          - On the `"repaired"` path, acquires the catalog lock (`SHARE ROW
            EXCLUSIVE`) and then `SHARE` locks on the view's referenced base
            tables in deterministic sorted order before clearing and
            repopulating the store (with bounded retry on lock timeout /
            deadlock). Under `READ COMMITTED` (and for transactions whose
            snapshot starts after the repair commits), in-flight writers commit
            or roll back first, later writers wait until the repair commits,
            and concurrent readers (`ACCESS SHARE`) remain unblocked. Under
            `REPEATABLE READ` and `SERIALIZABLE`, manager-installed triggers
            additionally fence the view's catalog row with `SELECT ... FOR SHARE`:
            concurrent writers serialize cleanly without blocking each other,
            while any transaction whose snapshot predates `repair_view()` (or
            initial view registration/rebuild) fails closed with SQLSTATE
            `40001` (`serialization_failure`) instead of applying maintenance
            against a stale catalog or backing-table snapshot.
          - On the `"rebuilt"` path (schema drift or missing triggers),
            rebuilds via `register_view(..., force_rebuild=True)`, whose
            `DROP`/`CREATE TRIGGER` DDL serializes writers (`ACCESS EXCLUSIVE`
            / `SHARE ROW EXCLUSIVE`, which also blocks readers while running).
        - MySQL/MariaDB (InnoDB, `READ COMMITTED`, `REPEATABLE READ`, and
          `SERIALIZABLE`): `_repair_view_contents()` runs in a transaction-local
          `REPEATABLE READ` transaction (without altering the session's own
          `transaction_isolation`) and acquires clustered-index next-key shared
          locks (`LOCK IN SHARE MODE`) on all referenced base tables in
          deterministic sorted order before clearing and repopulating the
          backing store, serializing with concurrent writers under all three
          isolation levels regardless of `binlog_format` (with bounded retry on
          transient InnoDB deadlock/lock-timeout/snapshot-conflict errors
          1213/1205/1020).
        - SQLite: writes are serialized database-wide.

        Raises ``TransactionOwnershipError`` (before any SQL, through
        ``_manager_owned_operation``) on a connection with an open transaction
        on every dialect, so the repair never commits or, on MySQL/MariaDB
        where it rolls back its own read snapshots, discards the caller's
        uncommitted work.
        """
        catalog = self.get_catalog()
        if view_name:
            resolved = self._resolve_user_view_name(view_name, catalog)
            if resolved not in catalog:
                raise KeyError(f"View {view_name!r} is not registered in {self.catalog_table}")
            target_names = [resolved]
        else:
            target_names = list(catalog.keys())

        schemas = self.fetch_schema()
        plain_views, cur_schema = self._fetch_plain_views(exclude_views=list(catalog.keys()))
        results: Dict[str, str] = {}
        for idx, target_name in enumerate(target_names):
            if idx > 0:
                # Each prior view committed its own transaction, releasing the
                # catalog lock; re-acquire it and refresh metadata before
                # repairing or rebuilding the next view.
                self._lock_catalog_for_change()
                catalog = self.get_catalog()
                if target_name not in catalog:
                    continue
                schemas = self.fetch_schema()
                plain_views, cur_schema = self._fetch_plain_views(exclude_views=list(catalog.keys()))
            entry = catalog[target_name]
            v_name = entry["view_name"]
            plan = self._stored_plan(schemas, entry, plain_views=plain_views, current_schema=cur_schema)
            self._refuse_mysql_temporary_shadows(
                [*_base_table_names(plan), plan.backing_table_name, *plan.auxiliary_table_names]
            )
            sig = self._compute_signature(plan, schemas)
            extra_ddls = (
                {target_name: plan.readonly_trigger_ddls}
                if plan.readonly_trigger_ddls
                else None
            )
            drift_catalog = (
                {target_name: entry} if self.dialect == Dialect.POSTGRES else catalog
            )
            drift_map = self._views_trigger_drift(
                drift_catalog, extra_ddls_by_view=extra_ddls
            )
            drift_status = self._trigger_drift_of(target_name, plan, drift_map)
            # On MySQL/MariaDB, triggers live on the parent partitioned table
            # (not per-partition), so partitions_changed only requires an
            # in-place transactional repopulation + snapshot refresh (avoids
            # UnsafeReplacementError from non-atomic DDL rebuild).
            has_trigger_drift = drift_status is not None and not (
                self.dialect == Dialect.MYSQL
                and drift_status == "partitions_changed"
                and self._trigger_relation_mismatch(plan) is None
            )
            if rebuild_on_schema_drift and (sig != entry["signature_hash"] or has_trigger_drift):
                # Rebuilt under exactly the acceptance stored with the view
                # (never a blanket override of per-code limitations).
                self.register_view(
                    entry["view_sql"],
                    populate=True,
                    force_rebuild=True,
                    ignore_limitations=self.ignore_limitations,
                    accept_limitations=self._stored_accept(entry),
                )
                results[v_name] = "rebuilt"
            else:
                self._repair_view_contents(plan, v_name, schemas=schemas)
                results[v_name] = "repaired"
        return results

    def _mysql_current_database(self, end_read: bool = True) -> Optional[str]:
        """The connection's default database (``None`` if unknown).

        ``end_read=False`` keeps the connection's transaction open (the caller owns it)."""
        try:
            with self._cursor() as cur:
                cur.execute("SELECT DATABASE();")
                row = cur.fetchone()
            if end_read:
                self._rollback()
        except Exception:
            if end_read:
                self._rollback()
            return None
        return str(row[0]) if row and row[0] else None

    def _mysql_lock_probe_stmts(
        self, plan: Any, schemas: Optional[Dict[str, TableSchema]] = None, end_read: bool = True
    ) -> List[str]:
        """The shared-lock probes that serialize a repopulation with every writer of ``plan``'s
        base tables (see ``_mysql_base_table_lock_stmts``); run them first in a transaction-local
        REPEATABLE READ (or SERIALIZABLE) transaction. ``end_read=False``: inside the caller's
        transaction (the metadata reads do not end it)."""
        if schemas is None:
            schemas = self.fetch_schema()
        return _mysql_base_table_lock_stmts(
            plan,
            schemas=schemas,
            object_prefix=self.object_prefix,
            current_db=self._mysql_current_database(end_read=end_read),
            foreign_schema=lambda db, table: self._mysql_foreign_table_keys(db, table, end_read=end_read),
        )

    @staticmethod
    def _run_lock_probes(cur: Any, stmts: Sequence[str]) -> None:
        for lock_sql in stmts:
            cur.execute(lock_sql)
            if callable(getattr(cur, "fetchall", None)):
                cur.fetchall()

    def _clear_view_contents(self, cur: Any, plan: Any) -> None:
        """Empty one view's store and auxiliary tables (re-seeding the auxiliary rows)."""
        for aux_t in plan.auxiliary_table_names:
            cur.execute(f"DELETE FROM {aux_t};")
        for aux_ddl in plan.auxiliary_table_ddls:
            tokens = sqlglot.tokenize(aux_ddl, read=_sqlglot_dialect(self.dialect))
            if tokens and tokens[0].token_type == SQLGlotTokenType.INSERT:
                cur.execute(aux_ddl)
        cur.execute(f"DELETE FROM {plan.backing_table_name};")

    def _mysql_foreign_table_keys(self, db: str, table: str, end_read: bool = True) -> Optional[TableSchema]:
        """Primary key and column names of ``db.table`` (a table of another database) from the
        information schema, ``None`` when the table or its keys cannot be read."""
        try:
            with self._cursor() as cur:
                self._execute_param(
                    cur,
                    bound_sql(
                        "SELECT column_name FROM information_schema.statistics "
                        "WHERE table_schema = ", Slot.NEXT, " AND table_name = ", Slot.NEXT, " AND index_name = 'PRIMARY' "
                        "ORDER BY seq_in_index"
                    ),
                    (db, table),
                )
                pk_cols = [str(r[0]) for r in cur.fetchall()]
                self._execute_param(
                    cur,
                    bound_sql(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = ", Slot.NEXT, " AND table_name = ", Slot.NEXT, " ORDER BY ordinal_position"
                    ),
                    (db, table),
                )
                cols = [str(r[0]) for r in cur.fetchall()]
            if end_read:
                self._rollback()
        except Exception:
            if end_read:
                self._rollback()
            return None
        if not cols:
            return None
        return TableSchema(
            name=table,
            columns={c: ColumnDef(name=c, data_type="", primary_key=c in pk_cols) for c in cols},
            pk_columns=tuple(pk_cols),
        )

    def _repair_view_contents(
        self,
        plan: Any,
        v_name: str,
        *,
        schemas: Optional[Dict[str, TableSchema]] = None,
    ) -> None:
        """Repopulate one view from scratch in a single transaction.

        The watermark is taken over first, in the same transaction as the
        repopulation: the catalog row is locked and marked as populated (so
        triggers stop excluding any range), which fences out any running
        backfill (its next ownership check fails and it stops). A backfill
        batch in flight locks its store rows before the catalog row, i.e. in
        the opposite order, so the engine may choose this transaction as a
        deadlock victim (or it may hit the lock wait timeout). The whole
        transaction was rolled back and is re-run from scratch, which is exact;
        after the retries are exhausted the engine error propagates with the
        view unchanged.
        """
        pg_lock_targets = (
            _postgres_base_table_lock_targets(plan, object_prefix=self.object_prefix)
            if self.dialect == Dialect.POSTGRES
            else []
        )
        mysql_lock_stmts = (
            self._mysql_lock_probe_stmts(plan, schemas) if self.dialect == Dialect.MYSQL else []
        )
        attempt = 0
        while True:
            if self.dialect == Dialect.MYSQL:
                # Close any read-only snapshot left by get_catalog()/fetch_schema()
                # before opening the repair cursor so transaction-local REPEATABLE
                # READ applies cleanly without altering the session's own
                # transaction_isolation.
                self._rollback()
            with self._cursor() as cur:
                try:
                    if self.dialect == Dialect.POSTGRES:
                        # Re-acquire the catalog lock on retries and across
                        # multiple views in one repair_view() call (each view
                        # commits its own transaction) before locking base
                        # tables, preserving catalog -> base-table lock order
                        # with bulk_changes() and other lifecycle operations.
                        self._lock_catalog_for_change()
                        if pg_lock_targets:
                            cur.execute(
                                f"LOCK TABLE {', '.join(pg_lock_targets)} IN SHARE MODE;"
                            )
                    elif self.dialect == Dialect.MYSQL:
                        # Explicit START TRANSACTION prevents autocommit=True from
                        # splitting the catalog update, base-table locks, DELETE,
                        # and INSERT repopulation across separate transactions.
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
                        cur.execute("START TRANSACTION;")
                    parts_snapshot = (
                        self._pg_snapshot_partitions(cur, pg_lock_targets)
                        if self.dialect == Dialect.POSTGRES
                        else (
                            self._mysql_snapshot_partitions(
                                cur,
                                [t for _s, t, _k in plan.view_spec.engine_tables]
                                if plan.view_spec.engine_tables
                                else list(plan.view_spec.referenced_tables),
                            )
                            if self.dialect == Dialect.MYSQL
                            else None
                        )
                    )
                    if parts_snapshot is not None:
                        self._execute_param(
                            cur,
                            bound_sql(
                                f"UPDATE {self.catalog_table} SET backfill_cursor_pk = ", Slot.NEXT, ", "
                                "backfill_max_pk = ", Slot.NEXT, ", backfill_active = 0, backfill_owner = NULL, "
                                "partitions_json = ", Slot.NEXT, " "
                                "WHERE view_name = ", Slot.NEXT
                            ),
                            (
                                self._COMPLETED_MARKER_PK,
                                self._COMPLETED_MARKER_PK,
                                json.dumps(parts_snapshot),
                                v_name,
                            ),
                        )
                    else:
                        self._execute_param(
                            cur,
                            bound_sql(
                                f"UPDATE {self.catalog_table} SET backfill_cursor_pk = ", Slot.NEXT, ", "
                                "backfill_max_pk = ", Slot.NEXT, ", backfill_active = 0, backfill_owner = NULL "
                                "WHERE view_name = ", Slot.NEXT
                            ),
                            (self._COMPLETED_MARKER_PK, self._COMPLETED_MARKER_PK, v_name),
                        )
                    self._run_lock_probes(cur, mysql_lock_stmts)
                    self._clear_view_contents(cur, plan)
                    with self._maintenance_session(plan):
                        for stmt in plan.get_populate_statements(incremental_backfill=False):
                            cur.execute(stmt)
                    self._commit()
                    return
                except Exception as exc:
                    self._rollback()
                    if attempt >= self._BACKFILL_TRANSIENT_RETRIES or not (
                        self._is_transient_lock_error(exc)
                        or self._is_lock_timeout_error(exc)
                        or self._is_concurrent_group_insert_error(exc)
                        or self._is_snapshot_row_changed_error(exc)
                    ):
                        raise
            attempt += 1
            self._backfill_sleep(self._backfill_retry_delay(attempt))

    def _shadow_name(self, tbl: str) -> str:
        suf = "__shadow"
        if len(tbl) + len(suf) <= 62:
            return f"{tbl}{suf}"
        h = hashlib.sha1(tbl.encode("utf-8")).hexdigest()[:8]
        avail = 62 - len(suf) - 9
        return f"{tbl[:avail]}_{h}{suf}"

    def _old_name(self, tbl: str) -> str:
        suf = "__old"
        if len(tbl) + len(suf) <= 62:
            return f"{tbl}{suf}"
        h = hashlib.sha1(tbl.encode("utf-8")).hexdigest()[:8]
        avail = 62 - len(suf) - 9
        return f"{tbl[:avail]}_{h}{suf}"

    def _make_replace_view_ddl(self, reader_ddl: str) -> str:
        if re.search(r"^\s*CREATE\s+OR\s+REPLACE\b", reader_ddl, flags=re.IGNORECASE):
            return reader_ddl
        pattern = re.compile(
            r"^\s*CREATE\s+(?:ALGORITHM\s*=\s*[A-Za-z0-9_]+\s+)?VIEW\b",
            flags=re.IGNORECASE,
        )
        if pattern.search(reader_ddl):
            return pattern.sub(
                lambda m: re.sub(r"(?i)\bCREATE\b", "CREATE OR REPLACE", m.group(0), count=1),
                reader_ddl,
                count=1,
            )
        return reader_ddl

    def _build_shadow_swap_sqls(
        self,
        plan: MaterializedViewPlan,
        shadow_tbl: str,
        shadow_aux_map: Dict[str, str],
    ) -> List[str]:
        sqls: List[str] = []
        if self.dialect == Dialect.MYSQL:
            old_tbl = self._old_name(plan.backing_table_name)
            old_tables = [old_tbl]
            for aux_t in plan.auxiliary_table_names:
                old_tables.append(self._old_name(aux_t))
            sqls.append(build_drop_sql("TABLE", old_tables, dialect=self.dialect, allow_qualified=False))

            rename_pairs = [
                f"{plan.backing_table_name} TO {old_tbl}",
                f"{shadow_tbl} TO {plan.backing_table_name}",
            ]
            for aux_t, s_aux in shadow_aux_map.items():
                rename_pairs.append(f"{aux_t} TO {self._old_name(aux_t)}")
                rename_pairs.append(f"{s_aux} TO {aux_t}")

            sqls.append(f"RENAME TABLE {', '.join(rename_pairs)};")

            if plan.reader_view_ddl:
                sqls.append(self._make_replace_view_ddl(plan.reader_view_ddl))

            sqls.append(build_drop_sql("TABLE", old_tables, dialect=self.dialect, allow_qualified=False))

        else:  # SQLite and generic fallback
            sqls.append(build_drop_sql("VIEW", plan.view_name, dialect=self.dialect, allow_qualified=False))
            sqls.append(build_drop_sql("TABLE", plan.backing_table_name, dialect=self.dialect, allow_qualified=False))
            sqls.append(build_alter_rename_table_sql(shadow_tbl, plan.backing_table_name, dialect=self.dialect))
            for aux_t, s_aux in shadow_aux_map.items():
                sqls.append(build_drop_sql("TABLE", aux_t, dialect=self.dialect, allow_qualified=False))
                sqls.append(build_alter_rename_table_sql(s_aux, aux_t, dialect=self.dialect))
            if plan.reader_view_ddl:
                sqls.append(plan.reader_view_ddl)

        return sqls

    # ------------------------------------------------------------------
    # bulk_changes(): one manager-owned transaction, fail closed
    # ------------------------------------------------------------------

    _BULK_GUARD_SAVEPOINT = "__mv_bulk_guard"

    def _require_usable(self) -> None:
        reason = getattr(self, "_invalidated_reason", None)
        if reason is not None:
            raise BulkChangesConnectionError(
                f"this manager's connection was closed and discarded ({reason}); create a new "
                f"connection and manager"
            )

    def _invalidate_connection(self, reason: str) -> BulkChangesConnectionError:
        """Discard a connection whose state can no longer be trusted.

        Closing it makes the server (or SQLite) roll back whatever transaction
        it still has, so neither the caller nor a connection pool can commit
        half-restored state or reuse a session whose trigger-bypass flag is
        still set. SQLAlchemy pool proxies are invalidated (not returned to
        the pool). The manager refuses every later operation.
        """
        self._invalidated_reason = reason
        for layer in dbapi_connection_layers(self.conn):
            for method in ("invalidate", "close"):
                fn = getattr(layer, method, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
                    break
        return BulkChangesConnectionError(
            f"bulk_changes(): {reason}. The connection was closed (its open transaction is rolled "
            f"back by the server) and this manager can no longer be used. Maintenance objects of "
            f"other connections were never changed outside a transaction."
        )

    def _bulk_rollback(self, reason: str) -> None:
        """Roll back the manager-owned transaction or discard the connection."""
        try:
            if hasattr(self.conn, "rollback"):
                self.conn.rollback()
            elif dbapi_transaction_state(self.conn) is True:
                with self._cursor() as cur:
                    cur.execute("ROLLBACK;")
            if dbapi_transaction_state(self.conn) is not False:
                raise RuntimeError("the transaction is still open after rollback")
        except Exception as exc:
            raise self._invalidate_connection(f"{reason}, and rolling back failed ({exc!r})") from exc

    def _begin_bulk_transaction(self, cur: Any) -> None:
        if self.dialect == Dialect.SQLITE:
            # Take the database-wide writer reservation before anything is
            # suspended: no other connection can write unmaintained rows.
            cur.execute("BEGIN IMMEDIATE;")
        elif self.dialect == Dialect.MYSQL:
            # The refresh serializes with concurrent writers through locking
            # reads (shared next-key locks on the base tables, see
            # _bulk_refresh), which READ COMMITTED / READ UNCOMMITTED do not
            # take on gaps: a writer could then insert a row the refresh reads
            # from a stale snapshot while its trigger maintains the store
            # (lost or resurrected changes). Such a session runs the block's
            # transaction at REPEATABLE READ (transaction-local, the session's
            # own level is unchanged); SERIALIZABLE is kept.
            if self._mysql_session_isolation(cur) in ("READ-COMMITTED", "READ-UNCOMMITTED"):
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
            # Explicit, also on autocommit connections (COMMIT/ROLLBACK end it).
            cur.execute("START TRANSACTION;")
        # PostgreSQL: autocommit is off for the duration (see bulk_changes),
        # so the driver opens the transaction with the first statement.

    def _mysql_session_isolation(self, cur: Any) -> str:
        """The session's isolation level (``READ-COMMITTED``, ...); ends the read it opens.

        MySQL 8.0+ and MariaDB 11.1+ name the variable ``transaction_isolation``;
        older MariaDB only ``tx_isolation``."""
        level = ""
        for var in ("transaction_isolation", "tx_isolation"):
            try:
                cur.execute(f"SELECT @@SESSION.{var};")
                row = cur.fetchone()
                level = str(row[0]).upper().replace(" ", "-") if row and row[0] else ""
                break
            except Exception:
                continue
        self._rollback()
        return level

    def _bulk_maintenance_ddl_drop(self, cur: Any, entry: Dict[str, Any]) -> None:
        """Drop one view's maintenance triggers (SQLite: transactional DDL)."""
        if self.dialect == Dialect.SQLITE:
            for t_name in entry["trigger_names"]:
                if "__ro_" not in t_name and not t_name.endswith("__readonly"):
                    cur.execute(f"DROP TRIGGER IF EXISTS {t_name};")
        else:  # pragma: no cover - guarded by bulk_changes
            raise AssertionError(f"maintenance DDL is not transactional on {self.dialect}")

    def _bulk_plan(
        self,
        schemas: Dict[str, TableSchema],
        entry: Dict[str, Any],
        *,
        plain_views: Optional[Mapping[str, str]] = None,
        current_schema: Optional[str] = None,
        exclude_views: Sequence[str] = (),
    ) -> MaterializedViewPlan:
        return self._stored_plan(
            schemas,
            entry,
            plain_views=plain_views,
            current_schema=current_schema,
            exclude_views=exclude_views,
        )

    @staticmethod
    def _catalog_identity(catalog: Dict[str, Dict[str, Any]]) -> Dict[str, Tuple[Any, ...]]:
        return {
            name: (e["view_sql"], e["signature_hash"], tuple(e["trigger_names"]), tuple(e["function_names"]))
            for name, e in catalog.items()
        }

    def _bulk_require_unchanged_catalog(self, catalog: Dict[str, Dict[str, Any]], lock_clause: str) -> None:
        """Fail closed if views were registered, replaced or dropped meanwhile."""
        current = self._read_catalog(lock_clause, required=True)
        if self._catalog_identity(current) != self._catalog_identity(catalog):
            raise RuntimeError(
                "bulk_changes(): the registered materialized views changed while the block ran "
                f"(before: {sorted(catalog)}, now: {sorted(current)}); the bulk work was rolled "
                "back because the refresh could not cover them consistently"
            )

    def _bulk_refresh(
        self,
        cur: Any,
        targets: Sequence[Dict[str, Any]],
        use_shadow_swap: bool,
        recreate_triggers: bool,
        all_catalog_views: Optional[Sequence[str]] = None,
    ) -> None:
        """Repopulate every target view inside the current transaction.

        Each view's pk-range backfill watermark is taken over first, as
        repair_view() does: a running backfill stops at its next batch and an
        interrupted one is recorded as complete (the view is fully
        repopulated). Any error propagates; the caller rolls back.
        """
        schemas = self.fetch_schema()
        target_names_excl = (
            list(all_catalog_views)
            if all_catalog_views is not None
            else [e["view_name"] for e in targets]
        )
        plain_views, cur_schema = self._fetch_plain_views(exclude_views=target_names_excl)
        for entry in targets:
            plan = self._bulk_plan(
                schemas,
                entry,
                plain_views=plain_views,
                current_schema=cur_schema,
                exclude_views=target_names_excl,
            )
            self._refuse_mysql_temporary_shadows(
                [*_base_table_names(plan), plan.backing_table_name, *plan.auxiliary_table_names]
            )
            self._execute_param(
                cur,
                bound_sql(
                    f"UPDATE {self.catalog_table} SET backfill_cursor_pk = ", Slot.NEXT, ", "
                    "backfill_max_pk = ", Slot.NEXT, ", backfill_active = 0, backfill_owner = NULL "
                    "WHERE view_name = ", Slot.NEXT
                ),
                (self._COMPLETED_MARKER_PK, self._COMPLETED_MARKER_PK, entry["view_name"]),
            )
            if self.dialect == Dialect.MYSQL:
                # Every writer of the view's base tables waits from here until
                # the commit (as in repair_view), so no change commits between
                # what the repopulation reads and what triggers apply.
                self._run_lock_probes(cur, self._mysql_lock_probe_stmts(plan, schemas, end_read=False))
            with self._maintenance_session(plan):
                if use_shadow_swap:
                    self._bulk_shadow_swap(cur, plan, entry)
                else:
                    self._clear_view_contents(cur, plan)
                    for stmt in plan.get_populate_statements(incremental_backfill=False):
                        cur.execute(stmt)
            if recreate_triggers or use_shadow_swap:
                self._bulk_maintenance_ddl_drop(cur, entry)
                for stmt in plan.trigger_ddls:
                    cur.execute(stmt)
                self._execute_param(
                    cur,
                    bound_sql(
                        f"UPDATE {self.catalog_table} SET trigger_names_json = ", Slot.NEXT, ", "
                        "function_names_json = ", Slot.NEXT, ", trigger_ddls_json = ", Slot.NEXT, " "
                        "WHERE view_name = ", Slot.NEXT
                    ),
                    (
                        json.dumps(list(plan.trigger_names)),
                        json.dumps(list(plan.function_names)),
                        json.dumps(list(plan.trigger_ddls)),
                        entry["view_name"],
                    ),
                )

    def _bulk_shadow_swap(self, cur: Any, plan: MaterializedViewPlan, entry: Dict[str, Any]) -> None:
        shadow_tbl = self._shadow_name(plan.backing_table_name)
        cur.execute(f"DROP TABLE IF EXISTS {shadow_tbl};")
        shadow_ddl = re.sub(
            rf"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\"{re.escape(plan.backing_table_name)}\"|`{re.escape(plan.backing_table_name)}`|{re.escape(plan.backing_table_name)})\b",
            f"CREATE TABLE {shadow_tbl}",
            plan.backing_table_ddl,
            count=1,
            flags=re.IGNORECASE,
        )
        if shadow_ddl == plan.backing_table_ddl:
            shadow_ddl = plan.backing_table_ddl.replace(
                f"CREATE TABLE {plan.backing_table_name}",
                f"CREATE TABLE {shadow_tbl}",
                1,
            )
        cur.execute(shadow_ddl)

        shadow_aux_map: Dict[str, str] = {}
        for aux_t, aux_ddl in zip(plan.auxiliary_table_names, plan.auxiliary_table_ddls):
            s_aux = self._shadow_name(aux_t)
            shadow_aux_map[aux_t] = s_aux
            cur.execute(f"DROP TABLE IF EXISTS {s_aux};")
            s_aux_ddl = re.sub(
                rf"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\"{re.escape(aux_t)}\"|`{re.escape(aux_t)}`|{re.escape(aux_t)})\b",
                f"CREATE TABLE {s_aux}",
                aux_ddl,
                count=1,
                flags=re.IGNORECASE,
            )
            if s_aux_ddl == aux_ddl:
                s_aux_ddl = aux_ddl.replace(f"CREATE TABLE {aux_t}", f"CREATE TABLE {s_aux}", 1)
            cur.execute(s_aux_ddl)

        def any_quoting(name: str) -> str:
            n = re.escape(name)
            return f'(?:"{n}"|`{n}`|{n})'

        for stmt in plan.get_populate_statements(incremental_backfill=False):
            s_stmt = stmt
            for verb in ("INSERT INTO", "MERGE INTO"):
                verb_re = verb.replace(" ", r"\s+")
                s_stmt = re.sub(
                    rf"\b{verb_re}\s+{any_quoting(plan.backing_table_name)}\b",
                    f"{verb} {shadow_tbl}",
                    s_stmt,
                    flags=re.IGNORECASE,
                )
            for aux_t, s_aux in shadow_aux_map.items():
                for verb in ("INSERT INTO", "MERGE INTO", "FROM", "JOIN"):
                    verb_re = verb.replace(" ", r"\s+")
                    s_stmt = re.sub(
                        rf"\b{verb_re}\s+{any_quoting(aux_t)}\b",
                        f"{verb} {s_aux}",
                        s_stmt,
                        flags=re.IGNORECASE,
                    )
            # Column references qualified by a live table name (e.g. SQLite's
            # ON CONFLICT ... SET __mv_row_count = <store>.__mv_row_count + 1)
            # must name the shadow table being populated, or the statement
            # fails (or reads the live table).
            for live_t, shadow_t in [(plan.backing_table_name, shadow_tbl), *shadow_aux_map.items()]:
                s_stmt = re.sub(
                    rf"(?<![\w.]){any_quoting(live_t)}\.", f"{shadow_t}.", s_stmt, flags=re.IGNORECASE
                )
            cur.execute(s_stmt)

        # The maintenance functions/triggers reference the backing table by
        # name; they are re-created after the swap (see _bulk_refresh).
        self._bulk_maintenance_ddl_drop(cur, entry)
        for s in self._build_shadow_swap_sqls(plan, shadow_tbl, shadow_aux_map):
            cur.execute(s)
        if self.dialect == Dialect.SQLITE:
            # The SQLite swap drops and re-creates the reader view, and with
            # it its INSTEAD OF read-only triggers. PostgreSQL's CREATE OR
            # REPLACE VIEW keeps them.
            for ro_stmt in plan.readonly_trigger_ddls:
                cur.execute(ro_stmt)
        for idx_ddl in plan.index_ddls:
            cur.execute(idx_ddl)

    @contextmanager
    def bulk_changes(
        self,
        view_names: Optional[Sequence[str]] = None,
        use_shadow_swap: bool = False,
        drop_triggers: bool = False,
    ) -> Iterator[None]:
        """Run a block of base-table DML in one manager-owned transaction.

        PostgreSQL: maintenance is never suspended. The statement-level
        triggers maintain every view once per statement during the block,
        which is faster than suspending them and repopulating the views
        (docs/design-bulk-maintenance.md) and has none of the repopulation's
        races with concurrent writers. The block only gets the transaction
        contract below. ``use_shadow_swap`` and ``drop_triggers`` (which would
        suspend maintenance) are refused with ``ValueError`` before any SQL;
        ``view_names`` is only checked for unknown names (``KeyError``).

        SQLite, MySQL/MariaDB: row-by-row maintenance is suspended for the
        block, then the affected views are repopulated, all in the same
        transaction. This is a Python-only optimisation for large loads on the
        manager's connection.

        Transaction ownership (as for the other lifecycle operations): the
        manager owns the transaction. A connection with an open transaction,
        or whose driver does not report its transaction state, is refused with
        ``TransactionOwnershipError`` before any SQL. The body's statements on
        the manager's connection, the refresh and (where used) trigger DDL run
        in one transaction that is committed when the block exits normally and
        rolled back on any exception (including ``KeyboardInterrupt``); the
        exception propagates. Autocommit connections run in one explicit
        transaction (PostgreSQL autocommit is switched off for the duration and
        restored). The body must not commit or roll back the connection:
        that is detected, the work after it is rolled back and
        ``BulkChangesTransactionError`` is raised (work the body committed
        itself stays committed). On SQLite and MySQL/MariaDB maintenance is
        then restored and the views are refreshed in a new transaction; on
        PostgreSQL nothing was suspended, so nothing needs restoring.

        How maintenance is suspended for the body on SQLite and MySQL/MariaDB
        (never globally outside a transaction):
        - MySQL/MariaDB: the session variable ``@__matview_skip_triggers``
          and DML only. ``use_shadow_swap`` and ``drop_triggers`` need DDL,
          which commits implicitly, and are refused with ``ValueError``
          before any SQL. The variable is cleared on every exit; if that
          fails the connection is closed (``BulkChangesConnectionError``).
          The session bypass suspends the triggers of every registered view
          on this connection, so ``view_names`` must name every registered
          view (``ValueError`` otherwise).
        - SQLite: ``BEGIN IMMEDIATE`` (database-wide writer reservation),
          then the maintenance triggers are dropped and re-created inside the
          transaction.

        SQLite, MySQL/MariaDB: every target view is repopulated and its
        pk-range backfill watermark is taken over in the same transaction (as
        ``repair_view`` does): a running backfill stops at its next batch, an
        interrupted one is recorded as complete.

        Failures are never swallowed: any error rolls the whole transaction
        back, which also restores the original maintenance objects. If the
        rollback itself fails, the connection is closed and the manager
        becomes unusable (``BulkChangesConnectionError``).
        """
        self._require_usable()
        if self.dialect == Dialect.POSTGRES and (use_shadow_swap or drop_triggers):
            raise ValueError(
                "bulk_changes(use_shadow_swap=True / drop_triggers=True) is not supported on "
                "PostgreSQL: its statement-level triggers maintain the views during the block "
                "(once per statement), so there is no maintenance to suspend and no refresh."
            )
        if self.dialect == Dialect.MYSQL and (use_shadow_swap or drop_triggers):
            raise ValueError(
                "bulk_changes(use_shadow_swap=True / drop_triggers=True) is not supported on "
                "MySQL/MariaDB: DDL (DROP/CREATE TRIGGER, CREATE/RENAME TABLE) commits the "
                "transaction implicitly, so the bulk work could not be rolled back and other "
                "sessions would write without maintenance. Use the default DML-only mode."
            )
        self._require_idle_connection("bulk_changes")
        # PostgreSQL keeps its statement-level maintenance for the block.
        suspends = self.dialect != Dialect.POSTGRES
        session_bypass = self.dialect == Dialect.MYSQL and not drop_triggers

        restore_autocommit: List[Any] = []
        if self.dialect == Dialect.POSTGRES:
            physical = dbapi_connection_layers(self.conn)[-1]
            if getattr(physical, "autocommit", None) is True:
                physical.autocommit = False
                restore_autocommit.append(physical)

        catalog_lock = " LOCK IN SHARE MODE" if self.dialect == Dialect.MYSQL else ""
        mysql_flag_set = False
        pending: Optional[BaseException] = None
        self._lifecycle_depth = 1
        cur: Any = None
        try:
            cur = self.conn.cursor()
            try:
                self._begin_bulk_transaction(cur)
                # Where maintenance is suspended, the set of registered views
                # must not change while the block runs (the session bypass
                # also suspends a newly registered view's triggers, and the
                # refresh would not repopulate it): MySQL/MariaDB reads the
                # catalog with a locking read (which also opens no consistent
                # snapshot: with MariaDB's innodb_snapshot_isolation the refresh
                # would otherwise fail with error 1020 on backing rows a
                # concurrent writer committed); SQLite holds the writer
                # reservation. The refresh re-checks it. PostgreSQL suspends
                # nothing, so it needs no catalog lock.
                catalog = self._read_catalog(catalog_lock, required=True)
                if view_names:
                    resolved = [self._resolve_user_view_name(n, catalog) for n in view_names]
                    unknown = [n for n, r in zip(view_names, resolved) if r not in catalog]
                    if unknown:
                        raise KeyError(f"bulk_changes(): views not registered in {self.catalog_table}: {unknown}")
                    targets = [catalog[r] for r in dict.fromkeys(resolved)]
                else:
                    targets = list(catalog.values())
                if session_bypass:
                    left_out = sorted(set(catalog) - {t["view_name"] for t in targets})
                    if left_out:
                        raise ValueError(
                            f"bulk_changes(view_names=...) on {self.dialect.value}: the session "
                            f"trigger bypass also suspends maintenance of {left_out}, which would "
                            f"then be stale; include them in view_names (or pass none)"
                        )
                if self.dialect == Dialect.MYSQL:
                    # The flag alone does nothing: the triggers skip only while
                    # this session also holds its per-connection named lock,
                    # which bulk_changes() takes here and releases below (and
                    # the server releases when the connection ends). A session
                    # that merely sets the variable (stale pooled connection,
                    # copied code) is still maintained.
                    mysql_flag_set = True
                    cur.execute("SELECT GET_LOCK(CONCAT('__matview_bypass:', CONNECTION_ID()), 0);")
                    got = cur.fetchone()
                    if not got or got[0] != 1:
                        raise RuntimeError("bulk_changes(): could not take the session trigger-bypass lock")
                    cur.execute("SET @__matview_skip_triggers = 1;")
                if suspends and not session_bypass:
                    for entry in targets:
                        self._bulk_maintenance_ddl_drop(cur, entry)
                self._savepoint_create(cur, self._BULK_GUARD_SAVEPOINT)
            except BaseException:
                self._bulk_rollback("bulk_changes() setup failed")
                raise

            # The block runs as the caller: lifecycle operations are refused
            # inside it (the connection is in a transaction); reads join.
            self._lifecycle_depth = 0
            try:
                yield
            except BaseException:
                self._bulk_rollback("the bulk_changes() block raised")
                raise
            finally:
                self._lifecycle_depth = 1

            if mysql_flag_set:
                # Cleared inside the transaction, before anything commits: if
                # it cannot be cleared, closing the connection rolls back.
                try:
                    cur.execute("SET @__matview_skip_triggers = 0;")
                    cur.execute("DO RELEASE_LOCK(CONCAT('__matview_bypass:', CONNECTION_ID()));")
                except Exception as reset_exc:
                    raise self._invalidate_connection(
                        f"the session trigger-bypass flag could not be cleared ({reset_exc!r})"
                    ) from reset_exc
                mysql_flag_set = False

            body_ended_transaction: Optional[BaseException] = None
            if dbapi_transaction_state(self.conn) is not True:
                body_ended_transaction = RuntimeError("no transaction is open after the block")
            else:
                try:
                    self._savepoint_release(cur, self._BULK_GUARD_SAVEPOINT)
                except Exception as exc:
                    body_ended_transaction = exc
            if body_ended_transaction is not None:
                self._bulk_rollback("the bulk_changes() block ended the transaction")
                if not suspends:
                    raise BulkChangesTransactionError(
                        "the bulk_changes() block committed or rolled back the manager's transaction "
                        f"({body_ended_transaction!r}). Work after that point was rolled back; work it "
                        "committed is kept (and was maintained: PostgreSQL maintenance is never suspended)"
                    ) from body_ended_transaction
                try:
                    # Always the plain refresh (never the caller's shadow-swap
                    # mode): the simplest path that restores maintenance.
                    self._begin_bulk_transaction(cur)
                    self._bulk_require_unchanged_catalog(catalog, catalog_lock)
                    self._bulk_refresh(
                        cur,
                        targets,
                        False,
                        recreate_triggers=not session_bypass,
                        all_catalog_views=list(catalog.keys()),
                    )
                    self._commit()
                except BaseException as recovery_exc:
                    self._bulk_rollback("recovering from a block that ended the transaction failed")
                    names = [t["view_name"] for t in targets]
                    raise BulkChangesRecoveryError(
                        "the bulk_changes() block committed or rolled back the manager's transaction, "
                        f"and restoring maintenance/refreshing the views afterwards failed ({recovery_exc!r}). "
                        f"Views {names} do not reflect the work the block committed"
                        + (
                            "; their contents are stale although check_schema_drift() reports them "
                            "as ok (it cannot detect stale contents)"
                            if session_bypass
                            else " and their maintenance triggers are missing (check_schema_drift() "
                            "and sync_views() report \"triggers_missing\")"
                        )
                        + "; repair them with repair_view()",
                        names,
                    ) from recovery_exc
                raise BulkChangesTransactionError(
                    "the bulk_changes() block committed or rolled back the manager's transaction "
                    f"({body_ended_transaction!r}). Work after that point was rolled back; work it "
                    "committed is kept, maintenance was restored and the views were refreshed in a "
                    "new transaction"
                ) from body_ended_transaction

            try:
                if suspends:
                    self._bulk_require_unchanged_catalog(catalog, catalog_lock)
                    self._bulk_refresh(
                        cur,
                        targets,
                        use_shadow_swap,
                        recreate_triggers=not session_bypass,
                        all_catalog_views=list(catalog.keys()),
                    )
                self._commit()
                if dbapi_transaction_state(self.conn) is not False:
                    raise RuntimeError(
                        f"committing did not end the transaction on "
                        f"{type(self.conn).__module__}.{type(self.conn).__qualname__}"
                    )
            except BaseException:
                self._bulk_rollback("bulk_changes() refresh/commit failed")
                raise
        except BaseException as exc:
            pending = exc
            raise
        finally:
            self._lifecycle_depth = 0
            try:
                if cur is not None:
                    try:
                        cur.close()
                    except Exception:
                        pass  # never mask the operation's own outcome
                if mysql_flag_set and getattr(self, "_invalidated_reason", None) is None:
                    # User variables are not transactional: on every failure
                    # exit (after the rollback) the flag must be cleared, or the
                    # session keeps skipping maintenance.
                    try:
                        with self._cursor() as reset_cur:
                            reset_cur.execute("SET @__matview_skip_triggers = 0;")
                            reset_cur.execute("DO RELEASE_LOCK(CONCAT('__matview_bypass:', CONNECTION_ID()));")
                    except Exception as reset_exc:
                        raise self._invalidate_connection(
                            f"the session trigger-bypass flag could not be cleared ({reset_exc!r})"
                        ) from (pending or reset_exc)
            finally:
                if getattr(self, "_invalidated_reason", None) is None:
                    for layer in restore_autocommit:
                        layer.autocommit = True

    def _query_lower_name_set(self, sql: str) -> Optional[Set[str]]:
        """Execute a metadata query returning lowercase object names, or None if unavailable."""
        try:
            with self._cursor() as cur:
                cur.execute(sql)
                return {row[0].lower() for row in cur.fetchall() if row[0]}
        except Exception:
            self._rollback()
            return None

    def _get_live_table_names(self) -> Optional[Set[str]]:
        if self.dialect == Dialect.SQLITE:
            return self._query_lower_name_set(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
            )
        if self.dialect == Dialect.POSTGRES:
            return self._query_lower_name_set(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
                "UNION SELECT table_name FROM information_schema.views WHERE table_schema = current_schema();"
            )
        if self.dialect == Dialect.MYSQL:
            return self._query_lower_name_set(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE();"
            )
        return None

    def _get_live_trigger_names(self) -> Optional[Set[str]]:
        if self.dialect == Dialect.SQLITE:
            return self._query_lower_name_set(
                "SELECT name FROM sqlite_master WHERE type = 'trigger';"
            )
        if self.dialect == Dialect.POSTGRES:
            # Query pg_catalog.pg_trigger directly rather than
            # information_schema.triggers, which omits AFTER TRUNCATE triggers,
            # and scope by the trigger function's schema matching the catalog's
            # schema (so triggers on cross-schema source tables are included
            # while same-named triggers from another schema's installation are not).
            lit_cat = "'" + self.catalog_table.replace("'", "''") + "'"
            return self._query_lower_name_set(
                "SELECT t.tgname FROM pg_catalog.pg_trigger t "
                "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
                "JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace "
                "WHERE NOT t.tgisinternal "
                "AND pn.nspname = COALESCE("
                "  (SELECT cn.nspname FROM pg_catalog.pg_class cc "
                "   JOIN pg_catalog.pg_namespace cn ON cn.oid = cc.relnamespace "
                f"   WHERE cc.oid = pg_catalog.to_regclass({lit_cat})::oid),"
                "  pg_catalog.current_schema()"
                ");"
            )
        if self.dialect == Dialect.MYSQL:
            return self._query_lower_name_set(
                "SELECT trigger_name FROM information_schema.triggers WHERE trigger_schema = DATABASE();"
            )
        return None

    def _get_live_index_names(self) -> Optional[Set[str]]:
        if self.dialect == Dialect.SQLITE:
            return self._query_lower_name_set(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            )
        if self.dialect == Dialect.POSTGRES:
            return self._query_lower_name_set(
                "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema();"
            )
        if self.dialect == Dialect.MYSQL:
            return self._query_lower_name_set(
                "SELECT DISTINCT index_name FROM information_schema.statistics WHERE table_schema = DATABASE();"
            )
        return None

    @_manager_read_operation
    def diff_views(
        self,
        view_sqls: Optional[Sequence[str | ViewSpec] | str | ViewSpec] = None,
        schema_sql: Optional[str] = None,
        prune_removed: bool = False,
        indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
        strict: Optional[bool] = None,
        ignore_limitations: Optional[bool] = None,
        incremental_backfill: Optional[bool] = None,
        batch_size: Optional[int] = None,
        accept_limitations: Optional[Sequence[str]] = None,
    ) -> ViewDiffReport:
        """
        Compares desired compiled view plan(s) against `__matview_catalog` and live database
        metadata without mutating database schema state. Reports CREATE / REPLACE / ALTER / DROP / NOOP
        status, structured compilation diagnostics, and pending DDL statements.
        """
        effective_ignore = (
            self.ignore_limitations if ignore_limitations is None else ignore_limitations
        )
        effective_strict = self.strict if strict is None else strict
        schemas = self.fetch_schema(extra_schema_sql=schema_sql)
        catalog = self.get_catalog()
        live_tables = self._get_live_table_names()
        live_triggers = self._get_live_trigger_names()
        diffs: Dict[str, ViewDiff] = {}
        desired_names: Set[str] = set()

        if view_sqls is None:
            if not catalog:
                return ViewDiffReport({})
            specs_input: Sequence[str | ViewSpec] = [entry["view_sql"] for entry in catalog.values()]
        elif isinstance(view_sqls, (str, ViewSpec)):
            specs_input = [view_sqls]
        else:
            specs_input = view_sqls

        plain_views, cur_schema = self._fetch_plain_views(
            extra_schema_sql=schema_sql,
            exclude_views=list(catalog.keys()),
        )
        all_specs = parse_view_definitions(
            specs_input,
            known_tables={k.lower() for k in schemas},
            indexes=indexes,
            dialect=self.dialect,
            plain_views=plain_views,
            current_schema=cur_schema,
            schemas=schemas,
        )

        compiled_plans: List[MaterializedViewPlan] = []
        if self.dialect == Dialect.POSTGRES:
            # Compiled as registration compiles them (sources bound to their
            # schemas), so an unchanged view compares equal.
            schemas = self._pg_with_source_schemas(schemas)
        for v_spec in all_specs:
            # Classified and bound as registration does, so the plan (and its
            # stored types) of an unchanged view compares equal. A
            # hypothetical schema (schema_sql) is not the live one the engine
            # would bind against: compiled offline.
            if schema_sql is None:
                v_spec = self._classify_native_functions(
                    schemas, v_spec, plain_views=plain_views, current_schema=cur_schema
                )
            compiled_plans.append(
                generate_materialized_view(
                    schemas,
                    v_spec,
                    dialect=self.dialect,
                    ignore_limitations=effective_ignore,
                    accept_limitations=self._effective_accept(v_spec, catalog, accept_limitations),
                    object_prefix=self.object_prefix,
                    strict=effective_strict,
                    engine_version=self.engine_version,
                    pg_fillfactor=getattr(self, "pg_fillfactor", 80),
                    sqlite_strict_backing=getattr(self, "sqlite_strict_backing", False),
                    sqlite_without_rowid=getattr(self, "sqlite_without_rowid", True),
                    watermark_catalog_table=self.catalog_table if incremental_backfill else None,
                    repair_fence_catalog_table=self.catalog_table if self.dialect == Dialect.POSTGRES else None,
                    plain_views=plain_views,
                    current_schema=cur_schema,
                )
            )

        pg_trigger_drift: Dict[str, str] = {}
        if self.dialect == Dialect.POSTGRES and catalog:
            matched_catalog: Dict[str, Dict[str, Any]] = {}
            extra_ddls_by_view: Dict[str, Sequence[str]] = {}
            for p in compiled_plans:
                res_cat = self._resolve_catalog_name(p.view_name, catalog)
                if res_cat in catalog:
                    matched_catalog[res_cat] = catalog[res_cat]
                    if p.readonly_trigger_ddls:
                        extra_ddls_by_view[res_cat] = p.readonly_trigger_ddls
            if matched_catalog:
                pg_trigger_drift = self._pg_trigger_drift(
                    matched_catalog, extra_ddls_by_view=extra_ddls_by_view
                )

        for plan in compiled_plans:
            v_name = plan.view_name
            desired_names.add(v_name)
            sig = self._compute_signature(plan, schemas)

            resolved_cat_name = self._resolve_catalog_name(v_name, catalog)
            existing = catalog.get(resolved_cat_name)

            if existing is None:
                pending_changes = {
                    "backing_table": {"name": plan.backing_table_name, "action": "CREATE"},
                    "auxiliary_tables": [{"name": a, "action": "CREATE"} for a in plan.auxiliary_table_names],
                    "reader_view": {"name": plan.view_name, "action": "CREATE"},
                    "triggers": {
                        "to_create": list(plan.trigger_names),
                        "to_drop": [],
                        "unchanged": [],
                    },
                    "indexes": {
                        "to_create": list(plan.index_names),
                        "to_drop": [],
                        "unchanged": [],
                    },
                }
                diffs[v_name] = ViewDiff(
                    view_name=v_name,
                    status="CREATE",
                    has_changes=True,
                    strategy=plan.strategy.value,
                    current_strategy=None,
                    signature_hash=sig,
                    current_signature_hash=None,
                    diagnostics=plan.diagnostics,
                    pending_ddls=[*plan.create_structure_statements(), *plan.trigger_ddls],
                    pending_changes=pending_changes,
                    summary=f"View '{v_name}' is not registered; pending creation.",
                    plan=plan,
                )
            else:
                cat_sig = existing.get("signature_hash")
                cat_strat = existing.get("strategy")
                cat_backing = existing.get("backing_table", "")
                cat_trigs = set(existing.get("trigger_names", []))
                cat_trigs_lower = {t.lower() for t in cat_trigs}
                plan_trigs_lower = {t.lower() for t in plan.trigger_names}

                backing_exists = (
                    True if live_tables is None else (cat_backing.lower() in live_tables)
                )
                view_exists = (
                    True
                    if live_tables is None
                    else (
                        v_name.lower() in live_tables
                        or f"{self.object_prefix}{v_name}".lower() in live_tables
                    )
                )
                trigs_match = (
                    True if live_triggers is None else cat_trigs_lower.issubset(live_triggers)
                )
                pg_drift_reason = pg_trigger_drift.get(resolved_cat_name)

                is_clean_noop = (
                    cat_sig == sig
                    and backing_exists
                    and view_exists
                    and trigs_match
                    and pg_drift_reason is None
                    and cat_strat == plan.strategy.value
                )

                if is_clean_noop:
                    pending_changes = {
                        "backing_table": {"name": plan.backing_table_name, "action": "KEEP"},
                        "auxiliary_tables": [{"name": a, "action": "KEEP"} for a in plan.auxiliary_table_names],
                        "reader_view": {"name": plan.view_name, "action": "KEEP"},
                        "triggers": {
                            "to_create": [],
                            "to_drop": [],
                            "unchanged": list(plan.trigger_names),
                        },
                        "indexes": {
                            "to_create": [],
                            "to_drop": [],
                            "unchanged": list(plan.index_names),
                        },
                    }
                    diffs[v_name] = ViewDiff(
                        view_name=v_name,
                        status="NOOP",
                        has_changes=False,
                        strategy=plan.strategy.value,
                        current_strategy=cat_strat,
                        signature_hash=sig,
                        current_signature_hash=cat_sig,
                        diagnostics=plan.diagnostics,
                        pending_ddls=[],
                        pending_changes=pending_changes,
                        summary=f"View '{v_name}' is up to date; no pending changes.",
                        plan=plan,
                    )
                else:
                    query_sql_changed = (
                        _strip_sql_comments(existing.get("view_sql", ""), dialect=self.dialect).strip()
                        != _strip_sql_comments(
                            self._serialize_view_sql_with_indexes(plan), dialect=self.dialect
                        ).strip()
                    )
                    strategy_changed = cat_strat != plan.strategy.value
                    backing_changed = cat_backing != plan.backing_table_name
                    pg_drift_needs_replace = pg_drift_reason is not None
                    needs_replace = (
                        query_sql_changed
                        or strategy_changed
                        or backing_changed
                        or not backing_exists
                        or cat_sig != sig
                        or pg_drift_needs_replace
                    )

                    status = "REPLACE" if needs_replace else "ALTER"
                    live_trigs_for_cmp = live_triggers if live_triggers is not None else cat_trigs_lower
                    to_create_trigs = [
                        t
                        for t in plan.trigger_names
                        if needs_replace or t.lower() not in cat_trigs_lower or t.lower() not in live_trigs_for_cmp
                    ]
                    to_drop_trigs = (
                        list(cat_trigs)
                        if needs_replace
                        else [t for t in cat_trigs if t.lower() not in plan_trigs_lower]
                    )
                    to_create_lower = {t.lower() for t in to_create_trigs}
                    unchanged_trigs = (
                        []
                        if needs_replace
                        else [
                            t
                            for t in plan.trigger_names
                            if t.lower() in cat_trigs_lower and t.lower() not in to_create_lower
                        ]
                    )

                    reader_action = "REPLACE" if needs_replace else ("CREATE" if not view_exists else "KEEP")
                    pending_changes = {
                        "backing_table": {
                            "name": plan.backing_table_name,
                            "action": "REPLACE" if needs_replace else "KEEP",
                            "previous": cat_backing,
                        },
                        "auxiliary_tables": [
                            {"name": a, "action": "REPLACE" if needs_replace else "KEEP"}
                            for a in plan.auxiliary_table_names
                        ],
                        "reader_view": {
                            "name": plan.view_name,
                            "action": reader_action,
                        },
                        "triggers": {
                            "to_create": to_create_trigs,
                            "to_drop": to_drop_trigs,
                            "unchanged": unchanged_trigs,
                        },
                        "indexes": {
                            "to_create": list(plan.index_names),
                            "to_drop": [],
                            "unchanged": [],
                        },
                    }
                    if needs_replace:
                        pending_ddls = [*plan.drop_statements(), *plan.create_structure_statements(), *plan.trigger_ddls]
                        if pg_drift_needs_replace and not (
                            query_sql_changed
                            or strategy_changed
                            or backing_changed
                            or not backing_exists
                            or cat_sig != sig
                        ):
                            summary = f"View '{v_name}' has {pg_drift_reason}; pending REPLACE."
                        else:
                            summary = f"View '{v_name}' query, schema, or strategy changed; pending REPLACE."
                            if self._sqlite_unique_index_added(plan, schemas):
                                summary += (
                                    " A unique index was added to a source table after registration: the view "
                                    "stays unguarded for its columns until it is repaired (repair_view(); "
                                    "apply_schema_ddl() creates the index and repairs in one step)."
                                )
                    else:
                        trig_patterns = [
                            re.compile(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", re.IGNORECASE)
                            for t in to_create_trigs
                        ]
                        needed_fn_names: Set[str] = set()
                        matched_trig_ddls: List[str] = []
                        for stmt in plan.trigger_ddls:
                            if any(p.search(stmt) for p in trig_patterns):
                                matched_trig_ddls.append(stmt)
                                fn_m = re.search(
                                    r"\bEXECUTE\s+(?:FUNCTION|PROCEDURE)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(",
                                    stmt,
                                    re.IGNORECASE,
                                )
                                if fn_m:
                                    needed_fn_names.add(fn_m.group(1).lower())
                        fn_ddls = [
                            stmt
                            for stmt in plan.trigger_ddls
                            if any(
                                re.search(
                                    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:\"?{re.escape(fn)}\"?)\b",
                                    stmt,
                                    re.IGNORECASE,
                                )
                                for fn in needed_fn_names
                            )
                            and stmt not in matched_trig_ddls
                        ]
                        # Also pull in helper functions invoked via PERFORM from matched trigger functions
                        # (e.g., PostgreSQL Stage 3 multi-source reconcile functions).
                        helper_fn_names: Set[str] = set()
                        for stmt in fn_ddls:
                            for pm in re.finditer(
                                r"\bPERFORM\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(",
                                stmt,
                                re.IGNORECASE,
                            ):
                                cand = pm.group(1).lower()
                                if cand not in needed_fn_names:
                                    helper_fn_names.add(cand)
                        if helper_fn_names:
                            helper_ddls = [
                                stmt
                                for stmt in plan.trigger_ddls
                                if any(
                                    re.search(
                                        rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:\"?{re.escape(fn)}\"?)\b",
                                        stmt,
                                        re.IGNORECASE,
                                    )
                                    for fn in helper_fn_names
                                )
                                and stmt not in matched_trig_ddls
                                and stmt not in fn_ddls
                            ]
                            fn_ddls = helper_ddls + fn_ddls
                        view_repair_ddls = (
                            [plan.reader_view_ddl, *plan.readonly_trigger_ddls]
                            if not view_exists
                            else []
                        )
                        pending_ddls = view_repair_ddls + fn_ddls + matched_trig_ddls + list(plan.index_ddls)
                        summary = f"View '{v_name}' auxiliary objects changed; pending ALTER."

                    diffs[v_name] = ViewDiff(
                        view_name=v_name,
                        status=status,
                        has_changes=True,
                        strategy=plan.strategy.value,
                        current_strategy=cat_strat,
                        signature_hash=sig,
                        current_signature_hash=cat_sig,
                        diagnostics=plan.diagnostics,
                        pending_ddls=pending_ddls,
                        pending_changes=pending_changes,
                        summary=summary,
                        plan=plan,
                    )

        if prune_removed:
            for cat_name, cat_entry in catalog.items():
                if cat_name not in desired_names:
                    drop_ddls: List[str] = []
                    if self.dialect != Dialect.POSTGRES:
                        for t_name in cat_entry.get("trigger_names", []):
                            drop_ddls.append(build_drop_sql("TRIGGER", t_name, dialect=self.dialect, allow_qualified=False))
                    for fn_name in cat_entry.get("function_names", []):
                        drop_ddls.append(f"DROP FUNCTION IF EXISTS {fn_name if '(' in fn_name else fn_name + '()'} CASCADE;")
                    drop_ddls.append(build_drop_sql("VIEW", cat_name, dialect=self.dialect, allow_qualified=False))
                    if cat_entry.get("backing_table"):
                        drop_ddls.append(build_drop_sql("TABLE", cat_entry["backing_table"], dialect=self.dialect, allow_qualified=False))
                    for aux_t in cat_entry.get("aux_tables", []):
                        drop_ddls.append(build_drop_sql("TABLE", aux_t, dialect=self.dialect, allow_qualified=False))

                    pending_changes = {
                        "backing_table": {
                            "name": cat_entry.get("backing_table", ""),
                            "action": "DROP",
                        },
                        "auxiliary_tables": [
                            {"name": a, "action": "DROP"} for a in cat_entry.get("aux_tables", [])
                        ],
                        "reader_view": {"name": cat_name, "action": "DROP"},
                        "triggers": {
                            "to_create": [],
                            "to_drop": list(cat_entry.get("trigger_names", [])),
                            "unchanged": [],
                        },
                        "indexes": {"to_create": [], "to_drop": [], "unchanged": []},
                    }
                    diffs[cat_name] = ViewDiff(
                        view_name=cat_name,
                        status="DROP",
                        has_changes=True,
                        strategy=None,
                        current_strategy=cat_entry.get("strategy"),
                        signature_hash=None,
                        current_signature_hash=cat_entry.get("signature_hash"),
                        diagnostics=None,
                        pending_ddls=drop_ddls,
                        pending_changes=pending_changes,
                        summary=f"View '{cat_name}' is no longer declared; pending DROP.",
                        plan=None,
                    )

        return ViewDiffReport(diffs)

    @_manager_read_operation
    def diff_view(
        self,
        view_sql: str | ViewSpec,
        schema_sql: Optional[str] = None,
        indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
        strict: Optional[bool] = None,
        ignore_limitations: Optional[bool] = None,
        incremental_backfill: Optional[bool] = None,
        batch_size: Optional[int] = None,
    ) -> ViewDiff:
        """
        Compares a single desired view definition against `__matview_catalog` and live database
        metadata without mutating database schema state. Returns a `ViewDiff`.
        """
        report = self.diff_views(
            view_sqls=[view_sql],
            schema_sql=schema_sql,
            prune_removed=False,
            indexes=indexes,
            strict=strict,
            ignore_limitations=ignore_limitations,
            incremental_backfill=incremental_backfill,
            batch_size=batch_size,
        )
        if report:
            return next(iter(report.values()))
        raise ValueError("No view definition found to diff.")


# -----------------------------------------------------------------------------
# Public High-Level Convenience Functions & CLI
# -----------------------------------------------------------------------------


def _resolve_dialect_and_engine_version_unprobed(
    schema_sql_or_dict: Any,
    dialect: Optional[Dialect | str | EngineVersion],
    engine_version: Optional[EngineVersion | str],
) -> EngineVersion:
    is_conn = hasattr(schema_sql_or_dict, "cursor") or isinstance(
        schema_sql_or_dict, sqlite3.Connection
    )
    if engine_version is not None:
        def_d = dialect if not isinstance(dialect, EngineVersion) else dialect.dialect
        return parse_engine_version(engine_version, default_dialect=def_d)
    if isinstance(dialect, EngineVersion):
        return dialect
    if isinstance(dialect, str) and dialect.strip():
        if ":" in dialect or "-" in dialect or "mariadb" in dialect.lower() or any(
            ch.isdigit() for ch in dialect.replace("sqlite3", "")
        ):
            return parse_engine_version(dialect)
        if is_conn:
            return detect_engine_version(schema_sql_or_dict, hint_dialect=dialect)
        return parse_engine_version(dialect)
    if is_conn:
        return detect_engine_version(schema_sql_or_dict, hint_dialect=dialect)
    return parse_engine_version(dialect or Dialect.SQLITE)


def _apply_pg_offline_nondet_metadata(
    schema_sql: str,
    schemas: Dict[str, TableSchema],
    resolved_ev: EngineVersion,
) -> Tuple[Dict[str, TableSchema], EngineVersion]:
    """Mark offline PostgreSQL columns whose collation (explicit, or through a
    domain/composite/range type) is nondeterministic, from the schema DDL."""
    offline_colls, offline_types = pg_offline_nondet_collations(schema_sql)
    if not offline_colls and not offline_types:
        return schemas, resolved_ev
    merged_colls = resolved_ev.pg_nondeterministic_collations | offline_colls
    merged_types = resolved_ev.pg_nondeterministic_types | offline_types
    resolved_ev = replace(
        resolved_ev,
        pg_nondeterministic_collations=merged_colls,
        pg_nondeterministic_types=merged_types,
    )

    def _known(qn: Optional[Tuple[Optional[str], str]], known: frozenset[str]) -> bool:
        if qn is None:
            return False
        ns, nm = qn
        return (f"{ns}.{nm}" if ns is not None else nm) in known

    updated_schemas: Dict[str, TableSchema] = {}
    for t_k, ts_v in schemas.items():
        new_cols: Dict[str, ColumnDef] = {}
        changed_ts = False
        for c_k, c_v in ts_v.columns.items():
            ref = None if c_v.nondeterministic_collation else pg_type_ref(c_v.data_type or "")
            # An explicit column COLLATE overrides any underlying domain collation.
            is_nd = ref is not None and (
                _known(ref.collation, merged_colls) if ref.collation is not None else _known(ref.name, merged_types)
            )
            if is_nd:
                new_cols[c_k] = replace(c_v, nondeterministic_collation=True)
                changed_ts = True
            else:
                new_cols[c_k] = c_v
        updated_schemas[t_k] = replace(ts_v, columns=new_cols) if changed_ts else ts_v
    return updated_schemas, resolved_ev


def _resolve_dialect_and_engine_version(
    schema_sql_or_dict: Any,
    dialect: Optional[Dialect | str | EngineVersion],
    engine_version: Optional[EngineVersion | str],
) -> EngineVersion:
    resolved = _resolve_dialect_and_engine_version_unprobed(schema_sql_or_dict, dialect, engine_version)
    if hasattr(schema_sql_or_dict, "cursor") or isinstance(schema_sql_or_dict, sqlite3.Connection):
        # Explicit versions skip detection but not the probe of the connection.
        _raw = unwrap_dbapi_connection(schema_sql_or_dict)[0]
        resolved = with_probed_pg_nondet_collations(
            _raw, with_probed_mysql_collation(_raw, with_probed_sqlite_statistics(_raw, resolved))
        )
    return resolved



def _registration_bind_session(conn: Any) -> binding.RegistrationSession | binding.CannotBind:
    """The binding session of a registration on ``conn``. On PostgreSQL
    matview resolves the view's names with pg_temp searched last (pinned
    search_path), as the owned connection, which has no temporary tables,
    binds them: the caller's temporary tables never capture them."""
    session = binding.capture_session(conn)
    if isinstance(session, binding.RegistrationSession) and session.engine == "postgres":
        session = replace(session, temp_relations=frozenset())
    return session


def _created_relation_sql(plan: MaterializedViewPlan, name: str, dialect: Dialect) -> str:
    """The relation named ``name`` as the plan's own CREATE statement spells
    it (quoting and schema), so the catalog resolves it as the DDL did."""
    sg = _sqlglot_dialect(dialect)
    for ddl in (plan.reader_view_ddl, *plan.create_structure_statements()):
        if not ddl:
            continue
        try:
            tree = sqlglot.parse_one(ddl, read=sg)
        except sqlglot.errors.SqlglotError:
            continue
        target = tree.this if isinstance(tree, sqlglot_exp.Create) else None
        if isinstance(target, sqlglot_exp.Schema):
            target = target.this
        if isinstance(target, sqlglot_exp.Table) and target.name == name:
            return target.sql(dialect=sg)
    raise AssertionError(f"plan {plan.view_name!r} has no CREATE statement for {name!r}")

def _parse_session_pins(raw: Optional[str]) -> Tuple[Tuple[Tuple[str, int], ...], bool]:
    """The session settings a view was registered under (``ViewSpec.session_pins``, ``strict_dml``) as stored in
    the catalog."""
    if not raw:
        return (), False
    stored = json.loads(raw)
    return tuple((str(name), int(value)) for name, value in stored["pins"]), bool(stored["strict_dml"])


def _with_session_pins(spec: ViewSpec, pins: Tuple[Tuple[str, int], ...], strict_dml: bool) -> ViewSpec:
    """``spec`` (and its additional views) under the session settings of the registration, not those of the
    session that now compiles it (a bulk change, a check or a repair runs in whichever session the caller has)."""
    additional = tuple(_with_session_pins(a, pins, strict_dml) for a in spec.additional_views)
    return replace(spec, session_pins=pins, strict_dml=strict_dml, additional_views=additional)


def _pinned_session_settings(bound: binding.BoundView) -> Tuple[Tuple[str, int], ...]:
    """The MYSQL_PINNED_SESSION_SETTINGS as the registering session had them when the view was bound."""
    if bound.engine not in ("mysql", "mariadb"):
        return ()
    values = dict(bound.settings)
    return tuple((name, int(values[name])) for name in MYSQL_PINNED_SESSION_SETTINGS)


def _strict_dml(bound: binding.BoundView) -> bool:
    """Whether the registering session's ``sql_mode`` makes a truncation an error in INSERT and UPDATE (the
    triggers of the view run under that mode): STRICT_TRANS_TABLES or STRICT_ALL_TABLES, whose scope covers
    the transactional InnoDB tables the maintenance writes."""
    if bound.engine not in ("mysql", "mariadb"):
        return False
    modes = {mode.strip().upper() for mode in dict(bound.settings).get("sql_mode", "").split(",")}
    return bool(modes & {"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"})


def _refuse_unsafe_mysql_dependencies(view_name: str, bound: binding.BoundView) -> None:
    """Refuse a MySQL/MariaDB view that reads a table outside the writer's transaction or calls a stored
    function that is not deterministic, as the engine reports them (``information_schema``).

    A table of a storage engine other than InnoDB (MyISAM, MEMORY, CSV, ARCHIVE, BLACKHOLE, Aria, which
    MariaDB makes crash-safe but not transactional) keeps its rows on ROLLBACK, while the maintenance
    triggers' writes to the matview tables (InnoDB) are undone: the view would differ from the live view.
    A function declared NOT DETERMINISTIC has no result a later read could be compared with."""
    if bound.engine not in ("mysql", "mariadb"):
        return
    foreign = [(r, r.storage_engine) for r in bound.relations if r.is_base and (r.storage_engine or "").lower() != "innodb"]
    if foreign:
        listed = ", ".join(f"{r.schema}.{r.name} ({engine or 'no storage engine reported'})" for r, engine in foreign)
        remedy = "; ".join(
            "ALTER TABLE " + ".".join(f"`{part.replace('`', '``')}`" for part in (r.schema, r.name)) + " ENGINE=InnoDB"
            for r, _ in foreign
        )
        raise UnsupportedMaterializedViewError(
            f"View {view_name!r}: it reads {listed}, which {'is' if len(foreign) == 1 else 'are'} not InnoDB. A table "
            f"of another storage engine takes no part in the writer's transaction: after a ROLLBACK it keeps the rows "
            f"the transaction wrote while the maintained view loses them, so the view would differ from the live view. "
            f"Remedy: {remedy} (every table the view reads must be InnoDB)."
        )
    # Guard for the follow-up that re-admits table-free stored functions (today every stored-function call is
    # refused, see the binder): such a function must be declared DETERMINISTIC, the only thing the catalog can verify.
    volatile = [f for f in bound.functions if f.volatility == "volatile"]
    if volatile:
        listed = ", ".join(f"{f.schema}.{f.name}" if f.schema else f.name for f in volatile)
        raise UnsupportedMaterializedViewError(
            f"View {view_name!r}: it calls {listed}, declared NOT DETERMINISTIC, so its result is not a function of "
            f"the base-table rows and a maintained view cannot stay equal to a later read of the live view. "
            f"Remedy: if the result depends only on the arguments, recreate the function as DETERMINISTIC "
            f"(ALTER FUNCTION cannot change it: DROP FUNCTION, then CREATE FUNCTION ... DETERMINISTIC); otherwise let "
            f"the writer store the value in a column of the base table and select that column."
        )


_TABLE_FINGERPRINTS_SQL_HEAD = """
WITH RECURSIVE tree(spec, oid) AS (
    SELECT x.spec, pg_catalog.to_regclass(x.spec)::pg_catalog.oid FROM unnest("""
_TABLE_FINGERPRINTS_SQL_TAIL = """::pg_catalog.text[]) AS x(spec)
    UNION
    SELECT t.spec, i.inhrelid FROM tree t JOIN pg_catalog.pg_inherits i ON i.inhparent = t.oid
)
SELECT t.spec,
       pg_catalog.md5(pg_catalog.string_agg(
           pg_catalog.concat_ws(',', c.oid, c.relname, c.relkind, c.relfilenode, columns.digest), ';' ORDER BY c.oid))
FROM tree t
JOIN pg_catalog.pg_class c ON c.oid = t.oid
CROSS JOIN LATERAL (
    SELECT pg_catalog.md5(pg_catalog.string_agg(
               pg_catalog.concat_ws(',', a.attnum, a.attname, a.attisdropped), ';' ORDER BY a.attnum)) AS digest
    FROM pg_catalog.pg_attribute a
    WHERE a.attrelid = c.oid AND a.attnum > 0
) AS columns
GROUP BY t.spec
"""

# The signature hash of a view over a relation a script changed (see _table_fingerprints): it matches no
# computed one, so sync_views rebuilds the view.
_REWRITTEN_IN_PLACE_SIGNATURE = "rewritten-in-place"


def _views_over_changed_relations(
    relations_by_view: Mapping[str, Sequence[str]],
    before: Mapping[str, Optional[str]],
    after: Mapping[str, Optional[str]],
) -> List[str]:
    """The views (sorted) reading a relation whose fingerprint differs between ``before`` and ``after``
    (a relation that appeared or vanished differs)."""
    changed = {relation for relation, digest in before.items() if after.get(relation) != digest}
    return sorted(view for view, relations in relations_by_view.items() if changed.intersection(relations))


def _with_bound_view(
    spec: ViewSpec,
    session: binding.RegistrationSession | binding.CannotBind,
    connect: Optional[Callable[[], Any]],
    engine: EngineSubdialect,
) -> ViewSpec:
    """Bind ``spec`` (and its additional views) on the engine
    (matview.binding) and attach what it reports: every base table a write
    to which can change the view and the columns read (``engine_tables``,
    ``engine_read_columns``: the triggers go on exactly these tables), and on
    PostgreSQL/MySQL/MariaDB the type (with collation) of every output column
    (``native_result_types``, in select-item order: the stored columns take
    exactly these types). A view that cannot be bound, or whose relations the
    engine cannot all report, is refused with the reason and a remedy, never
    maintained by a guess."""
    additional = tuple(_with_bound_view(a, session, connect, engine) for a in spec.additional_views)
    if additional != spec.additional_views:
        spec = replace(spec, additional_views=additional)
    bound = (
        session
        if isinstance(session, binding.CannotBind)
        else binding.bind_view(session, spec.original_select_sql or spec.raw_select_sql, connect)
    )
    if isinstance(bound, binding.CannotBind):
        raise UnsupportedMaterializedViewError(
            f"View {spec.view_name!r}: the engine must bind it to report its result types and the tables it reads, "
            f"and the view {bound}. Remedy: {bound.remedy}."
        )
    if not bound.relations_complete:
        remedies = binding.dependency_remedies(bound)
        assert remedies, f"no remedy for the incomplete relations of {bound.caveats}"
        raise UnsupportedMaterializedViewError(
            f"View {spec.view_name!r}: the engine cannot report every table the view reads "
            f"({'; '.join(bound.caveats)}), so matview cannot tell which writes change it. "
            f"Remedy: {'; or '.join(remedies)}."
        )
    _refuse_unsafe_mysql_dependencies(spec.view_name, bound)
    relations = {(r.schema, r.name): r.kind for r in bound.relations if r.is_base}
    read = bound.read_columns
    spec = replace(
        spec,
        engine_tables=tuple(sorted((s, n, relations.get((s, n), "table")) for s, n in bound.base_tables)),
        engine_read_columns=None if read is None else tuple(sorted(read)),
        engine_functions=(
            tuple(sorted({(f.schema, f.name) for f in bound.functions if f.schema not in (None, "pg_catalog")}))
            if engine == EngineSubdialect.POSTGRES
            else ()
        ),
        code_search_path=bound.code_search_path,
        session_pins=_pinned_session_settings(bound),
        strict_dml=_strict_dml(bound),
    )
    if engine == EngineSubdialect.SQLITE:
        return spec  # typed by the Python model (TODO.md, M2 remainder)
    # Keyed by matview's column names, matched by position; a definition with
    # a * (expanded by matview later) by the engine's own names, which the
    # expanded columns take. Either way registration checks every stored type.
    names = [it.alias.lower() for it in spec.select_items]
    if len(names) != len(bound.outputs):
        names = [o.name.lower() for o in bound.outputs]
    if len(set(names)) != len(names):
        raise UnsupportedMaterializedViewError(
            f"View {spec.view_name!r}: its output columns ({', '.join(o.name for o in bound.outputs)}) do not have "
            f"distinct names (compared case-insensitively), so the stored columns cannot be typed. Remedy: give "
            f"every output column a distinct alias, one that differs in more than case."
        )
    return replace(
        spec,
        native_result_types=tuple((n, o.column_type(engine.value)) for n, o in zip(names, bound.outputs)),
        bound_guc_output_error=bound.guc_output_error,
    )


def _base_table_names(plan: MaterializedViewPlan) -> List[str]:
    """The names of the base tables ``plan``'s view reads: the engine's
    dependencies, or matview's own reading when no engine bound it."""
    vs = plan.view_spec
    return [n for _, n, kind in vs.engine_tables if kind != "partition"] or list(vs.referenced_tables)


def _read_time_relations(plan: MaterializedViewPlan, conn: Any, engine: str, dialect: Dialect) -> Set[Tuple[str, str]]:
    """The base tables ``plan``'s reader view reads when the materialized
    view is queried (a HAVING subquery kept there, say): a write to one needs
    no trigger. The tables its DDL names, resolved by the engine on ``conn``;
    a name that is a CTE anywhere in it, or matview's own object, is left
    out, so the set never holds a table the reader does not read."""
    if not plan.reader_view_ddl:
        return set()
    try:
        tree = sqlglot.parse_one(plan.reader_view_ddl, read=_sqlglot_dialect(dialect))
    except sqlglot.errors.SqlglotError:
        return set()
    ctes = {c.alias_or_name.lower() for c in tree.find_all(sqlglot_exp.CTE)}
    own = {n.lower() for n in (plan.backing_table_name, *plan.auxiliary_table_names) if n}
    names = {
        sqlglot_exp.Table(this=t.this.copy(), db=t.args.get("db"), catalog=t.args.get("catalog")).sql(
            dialect=_sqlglot_dialect(dialect)
        )
        for t in tree.find_all(sqlglot_exp.Table)
        if t.name and t.name.lower() not in ctes and t.name.lower() not in own and t is not tree.this
    }
    return {r for r in binding.resolve_relations(conn, engine, sorted(names)) if r is not None}


def _dependency_mismatches(plan: MaterializedViewPlan, conn: Any, engine: str, dialect: Dialect) -> Dict[str, str]:
    """View name -> why the tables ``plan``'s triggers would go on (its own
    trigger DDL names, resolved by the engine on ``conn``) are not the tables
    the engine reports the view reads (less those its reader view reads when
    queried), for each (sub-)plan where they are not."""
    out: Dict[str, str] = {}
    for p in plan.sub_plans or (plan,):
        vs = p.view_spec
        expected = {(s, n) for s, n, kind in vs.engine_tables if kind != "partition"}
        if not expected or vs.dependency_mismatch:
            continue
        resolved = binding.resolve_relations(conn, engine, p.trigger_sources)
        missing = expected - {r for r in resolved if r is not None}
        if (
            None in resolved
            or not set(resolved) <= expected
            or (missing and not missing <= _read_time_relations(p, conn, engine, dialect))
        ):
            out[vs.view_name] = (
                f"the engine reports that the view reads {', '.join(f'{s}.{n}' for s, n in sorted(expected))}, "
                f"while matview's own reading of the definition finds {', '.join(p.trigger_sources) or 'no table'}"
            )
    return out


def _with_dependency_mismatches(spec: ViewSpec, mismatches: Mapping[str, str]) -> ViewSpec:
    return replace(
        spec,
        additional_views=tuple(_with_dependency_mismatches(a, mismatches) for a in spec.additional_views),
        dependency_mismatch=mismatches.get(spec.view_name, spec.dependency_mismatch),
    )


def _compile_on_engine_dependencies(
    compile_spec: Callable[[ViewSpec], MaterializedViewPlan], spec: ViewSpec, conn: Any, engine: str
) -> MaterializedViewPlan:
    """Compile ``spec``; where its triggers would not go on exactly the tables
    the engine reports (``ViewSpec.engine_tables``), compile it again with the
    dependency fallback: full refresh, with triggers on the engine's tables."""
    plan = compile_spec(spec)
    mismatches = _dependency_mismatches(plan, conn, engine, plan.dialect)
    if not mismatches:
        return plan
    plan = compile_spec(_with_dependency_mismatches(spec, mismatches))
    assert not _dependency_mismatches(plan, conn, engine, plan.dialect), "the dependency fallback installs on other tables"
    return plan


def generate_materialized_view(
    schema_sql_or_dict: str | Dict[str, TableSchema] | sqlite3.Connection | Any,
    view_sql_or_spec: str | ViewSpec,
    dialect: Optional[Dialect | str | EngineVersion] = None,
    ignore_limitations: bool = False,
    accept_limitations: Sequence[str] = (),
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
    indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
    incremental_backfill: bool = False,
    batch_size: int = 1000,
    strict: bool = False,
    engine_version: Optional[EngineVersion | str] = None,
    watermark_catalog_table: Optional[str] = None,
    pg_fillfactor: Optional[int] = 80,
    sqlite_strict_backing: bool = False,
    sqlite_without_rowid: bool = True,
    repair_fence_catalog_table: Optional[str] = None,
    plain_views: Optional[Mapping[str, str]] = None,
    current_schema: Optional[str] = None,
    *,
    silence_diagnostics: Sequence[str] = (),
) -> MaterializedViewPlan:
    """
    Compiles a `CREATE VIEW` SQL definition (or multi-view SQL script) and base table schema
    into a `MaterializedViewPlan`. Autodetects the database dialect and version when passed
    a live connection, or accepts `engine_version` (e.g. `'postgres:17'`, `'mariadb:11.4'`, `'mysql:8.4'`).
    """
    # A connection to a live server: its own result types, as registration
    # stores them. Any other connection (an emulation on SQLite, a driver
    # matview does not know) is compiled like a schema text, offline. The
    # binding session is read first: detecting the engine and introspecting
    # the schema below open a driver transaction on a connection that is not
    # in autocommit, and a session is read only from an idle connection.
    bind_session = (
        _registration_bind_session(schema_sql_or_dict)
        if binding.driver_family(schema_sql_or_dict) is not None
        and not (isinstance(view_sql_or_spec, ViewSpec) and view_sql_or_spec.engine_tables)
        else None
    )
    # matview's own reads (version probe, schema introspection) open a driver
    # transaction on a connection that is not in autocommit: end it again, so
    # an idle caller connection can be used for the next call (a transaction
    # of the caller's own is never ended).
    with binding.restoring_idle_caller(schema_sql_or_dict):
        resolved_ev = _resolve_dialect_and_engine_version(schema_sql_or_dict, dialect, engine_version)
        eff_dialect = resolved_ev.dialect

        eff_plain_views: Optional[Mapping[str, str]] = plain_views
        eff_current_schema: Optional[str] = current_schema
        if isinstance(schema_sql_or_dict, str):
            schemas = parse_table_schema(schema_sql_or_dict, dialect=eff_dialect)
            if eff_dialect == Dialect.POSTGRES:
                schemas, resolved_ev = _apply_pg_offline_nondet_metadata(
                    schema_sql_or_dict, schemas, resolved_ev
                )
            if eff_plain_views is None:
                eff_plain_views = parse_plain_views(schema_sql_or_dict, dialect=eff_dialect)
        elif hasattr(schema_sql_or_dict, "cursor") or isinstance(schema_sql_or_dict, sqlite3.Connection):
            schemas = introspect_database_schemas(
                schema_sql_or_dict,
                dialect=eff_dialect,
                object_prefix=object_prefix,
            )
            if eff_plain_views is None:
                eff_plain_views, eff_current_schema = introspect_plain_views(
                    schema_sql_or_dict,
                    dialect=eff_dialect,
                    object_prefix=object_prefix,
                )
            if eff_dialect == Dialect.POSTGRES and isinstance(view_sql_or_spec, str):
                view_sql_or_spec = binding.pg_canonicalize_overlong_identifiers(
                    schema_sql_or_dict, view_sql_or_spec
                )
        else:
            schemas = dict(schema_sql_or_dict)

    known_tables = {k.lower() for k in schemas}
    if isinstance(view_sql_or_spec, str) or (eff_plain_views and not view_sql_or_spec.referenced_plain_views):
        view_spec = parse_view_definition(
            view_sql_or_spec,
            known_tables=known_tables,
            indexes=indexes,
            dialect=eff_dialect,
            plain_views=eff_plain_views,
            current_schema=eff_current_schema,
            schemas=schemas,
        )
    elif indexes:
        parsed_idxs = tuple(
            parse_view_index_spec(ix, default_view_name=view_sql_or_spec.view_name, dialect=eff_dialect)
            for ix in indexes
        )
        view_spec = ViewSpec(
            view_name=view_sql_or_spec.view_name,
            raw_select_sql=view_sql_or_spec.raw_select_sql,
            base_table=view_sql_or_spec.base_table,
            joins=view_sql_or_spec.joins,
            referenced_tables=view_sql_or_spec.referenced_tables,
            select_items=view_sql_or_spec.select_items,
            where_clause=view_sql_or_spec.where_clause,
            group_by_cols=view_sql_or_spec.group_by_cols,
            having_clause=view_sql_or_spec.having_clause,
            has_cte=view_sql_or_spec.has_cte,
            has_window_func=view_sql_or_spec.has_window_func,
            has_compound_set_op=view_sql_or_spec.has_compound_set_op,
            has_top_level_distinct=view_sql_or_spec.has_top_level_distinct,
            has_distinct_on=view_sql_or_spec.has_distinct_on,
            has_limit_or_order=view_sql_or_spec.has_limit_or_order,
            has_subquery_in_from=view_sql_or_spec.has_subquery_in_from,
            user_indexes=view_sql_or_spec.user_indexes + parsed_idxs,
            additional_views=view_sql_or_spec.additional_views,
            original_select_sql=view_sql_or_spec.original_select_sql,
            referenced_plain_views=view_sql_or_spec.referenced_plain_views,
            native_aggregates=view_sql_or_spec.native_aggregates,
            native_scalar_types=view_sql_or_spec.native_scalar_types,
            native_result_types=view_sql_or_spec.native_result_types,
            unclassified_functions=view_sql_or_spec.unclassified_functions,
            functions_classified=view_sql_or_spec.functions_classified,
            sqlite_builtin_functions=view_sql_or_spec.sqlite_builtin_functions,
            nondeterministic_calls=view_sql_or_spec.nondeterministic_calls,
            application_functions=view_sql_or_spec.application_functions,
        )
    else:
        view_spec = view_sql_or_spec
    if isinstance(view_sql_or_spec, ViewSpec) and view_spec is not view_sql_or_spec:
        # What the engine bound for this definition (see _with_bound_view).
        view_spec = replace(
            view_spec,
            engine_tables=view_sql_or_spec.engine_tables,
            engine_read_columns=view_sql_or_spec.engine_read_columns,
            engine_functions=view_sql_or_spec.engine_functions,
            dependency_mismatch=view_sql_or_spec.dependency_mismatch,
            code_search_path=view_sql_or_spec.code_search_path,
            session_pins=view_sql_or_spec.session_pins,
            strict_dml=view_sql_or_spec.strict_dml,
        )

    live = bind_session is not None and (eff_dialect == Dialect.SQLITE) == (
        binding.driver_family(schema_sql_or_dict) == "sqlite"
    )
    if live and eff_dialect == Dialect.SQLITE:
        # Registration and a caller's own connection alike: the engine says which calls are deterministic.
        view_spec = with_sqlite_builtin_functions(
            schema_sql_or_dict, with_sqlite_function_classes(schema_sql_or_dict, view_spec)
        )
    if live and not view_spec.engine_tables:
        assert bind_session is not None
        view_spec = _with_bound_view(
            view_spec,
            bind_session,
            binding.owned_connector(schema_sql_or_dict),
            resolved_ev.subdialect,
        )

    def compile_spec(spec: ViewSpec) -> MaterializedViewPlan:
        return IncrementalViewCompiler(
            schemas=schemas,
            view_spec=spec,
            dialect=eff_dialect,
            ignore_limitations=ignore_limitations,
            accept_limitations=accept_limitations,
            silence_diagnostics=silence_diagnostics,
            object_prefix=object_prefix,
            incremental_backfill=incremental_backfill,
            batch_size=batch_size,
            strict=strict,
            engine_version=resolved_ev,
            watermark_catalog_table=watermark_catalog_table,
            pg_fillfactor=pg_fillfactor,
            sqlite_strict_backing=sqlite_strict_backing,
            sqlite_without_rowid=sqlite_without_rowid,
            repair_fence_catalog_table=repair_fence_catalog_table,
        ).compile()

    try:
        if not live:
            return compile_spec(view_spec)
        with binding.restoring_idle_caller(schema_sql_or_dict):
            return _compile_on_engine_dependencies(
                compile_spec, view_spec, schema_sql_or_dict, resolved_ev.subdialect.value
            )
    except RecursionError as exc:
        # Name-based column resolution that never terminates (for example a
        # derived-table alias equal to an inner table alias): refuse clearly.
        raise UnsupportedMaterializedViewError(
            f"View '{view_spec.view_name}' could not be analyzed: resolving its columns recursed without end "
            f"(typically a derived-table alias that equals an inner table alias, or mutually dependent CTE "
            f"columns). Rename the aliases so every derived table, CTE and table alias is distinct."
        ) from exc


def generate_materialized_views(
    schema_sql_or_dict: str | Dict[str, TableSchema] | sqlite3.Connection | Any,
    view_sqls: Sequence[str | ViewSpec] | str | ViewSpec,
    dialect: Optional[Dialect | str | EngineVersion] = None,
    ignore_limitations: bool = False,
    accept_limitations: Sequence[str] = (),
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
    indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
    incremental_backfill: bool = False,
    batch_size: int = 1000,
    strict: bool = False,
    engine_version: Optional[EngineVersion | str] = None,
    watermark_catalog_table: Optional[str] = None,
    pg_fillfactor: Optional[int] = 80,
    sqlite_strict_backing: bool = False,
    sqlite_without_rowid: bool = True,
    repair_fence_catalog_table: Optional[str] = None,
    plain_views: Optional[Mapping[str, str]] = None,
    current_schema: Optional[str] = None,
    *,
    silence_diagnostics: Sequence[str] = (),
) -> List[MaterializedViewPlan]:
    """
    Compiles one or more `CREATE VIEW` SQL definitions (including multi-view SQL scripts)
    into a flat list of `MaterializedViewPlan` objects.
    """
    resolved_ev = _resolve_dialect_and_engine_version(schema_sql_or_dict, dialect, engine_version)
    eff_dialect = resolved_ev.dialect

    eff_plain_views: Optional[Mapping[str, str]] = plain_views
    eff_current_schema: Optional[str] = current_schema
    if isinstance(schema_sql_or_dict, str):
        schemas = parse_table_schema(schema_sql_or_dict, dialect=eff_dialect)
        if eff_dialect == Dialect.POSTGRES:
            schemas, resolved_ev = _apply_pg_offline_nondet_metadata(
                schema_sql_or_dict, schemas, resolved_ev
            )
        if eff_plain_views is None:
            eff_plain_views = parse_plain_views(schema_sql_or_dict, dialect=eff_dialect)
    elif hasattr(schema_sql_or_dict, "cursor") or isinstance(schema_sql_or_dict, sqlite3.Connection):
        schemas = introspect_database_schemas(
            schema_sql_or_dict,
            dialect=eff_dialect,
            object_prefix=object_prefix,
        )
        if eff_plain_views is None:
            eff_plain_views, eff_current_schema = introspect_plain_views(
                schema_sql_or_dict,
                dialect=eff_dialect,
                object_prefix=object_prefix,
            )
    else:
        schemas = dict(schema_sql_or_dict)

    specs = parse_view_definitions(
        view_sqls,
        known_tables={k.lower() for k in schemas},
        indexes=indexes,
        dialect=eff_dialect,
        plain_views=eff_plain_views,
        current_schema=eff_current_schema,
        schemas=schemas,
    )
    plans: List[MaterializedViewPlan] = []
    for vs in specs:
        comp = IncrementalViewCompiler(
            schemas=schemas,
            view_spec=vs,
            dialect=eff_dialect,
            ignore_limitations=ignore_limitations,
            accept_limitations=accept_limitations,
            silence_diagnostics=silence_diagnostics,
            object_prefix=object_prefix,
            incremental_backfill=incremental_backfill,
            batch_size=batch_size,
            strict=strict,
            engine_version=resolved_ev,
            watermark_catalog_table=watermark_catalog_table,
            pg_fillfactor=pg_fillfactor,
            sqlite_strict_backing=sqlite_strict_backing,
            sqlite_without_rowid=sqlite_without_rowid,
            repair_fence_catalog_table=repair_fence_catalog_table,
        )
        plans.append(comp._compile_single_plan())
    return plans


def install_materialized_view_sqlite(
    conn: sqlite3.Connection,
    view_sql: str | ViewSpec,
    schema_sql: Optional[str] = None,
    populate: bool = True,
    incremental_backfill: bool = False,
    batch_size: int = 500,
    on_progress: Optional[Callable[[int, int], None]] = None,
    ignore_limitations: bool = False,
    accept_limitations: Sequence[str] = (),
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
    indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
    strict: bool = False,
    *,
    silence_diagnostics: Sequence[str] = (),
) -> MaterializedViewPlan:
    """Installs one or more materialized views directly into a live SQLite connection."""
    mgr = MaterializedViewManager(
        conn,
        dialect=Dialect.SQLITE,
        ignore_limitations=ignore_limitations,
        accept_limitations=accept_limitations,
        silence_diagnostics=silence_diagnostics,
        object_prefix=object_prefix,
        strict=strict,
    )
    return mgr.register_view(
        view_sql=view_sql,
        schema_sql=schema_sql,
        populate=populate,
        incremental_backfill=incremental_backfill,
        batch_size=batch_size,
        on_progress=on_progress,
        indexes=indexes,
        strict=strict,
    )

