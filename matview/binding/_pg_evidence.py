"""PostgreSQL catalog state, beyond column definitions, that a view's result
depends on and that can change without any row trigger firing.

The column definitions of the source tables are already part of the schema
signature. Further changes alter what the live view returns while leaving
every trigger silent, so the signature must see them (otherwise the view is
stale and ``check_schema_drift`` says ``ok``):

* ``ALTER TYPE .. RENAME VALUE`` of an enum the tables' columns use (directly
  or inside a domain, array, range, multirange or composite), or that a
  followed function depends on (takes, returns, uses in a ``BEGIN ATOMIC`` body): the stored
  text of existing values changes without a row change.
* a redefined user function the view calls (``CREATE OR REPLACE FUNCTION``,
  ``ALTER FUNCTION .. VOLATILITY``/``SET``): a function declared IMMUTABLE is
  trusted to depend only on its arguments, so its stored results are never
  recomputed by a write. The functions it calls are followed where the server
  records them (``pg_depend``: ``BEGIN ATOMIC`` bodies, operators, aggregate
  support functions); a function body written as source text names its callees
  only to the server at run time, so a callee redefined there is not seen. An
  aggregate is redefined by ``CREATE OR REPLACE AGGREGATE``: its
  ``pg_aggregate`` row is part of its line.
* ``ALTER COLUMN .. SET EXPRESSION`` of a stored generated column: the column
  is recomputed in place.
* two columns of one type that swap names (renames): name, type, nullability
  and key membership are as before, so the position of each column among the live
  ones is part of the evidence.

Not here: a rewrite with ``ALTER COLUMN .. TYPE <same type> USING <expr>``. Its
only catalog trace is a new ``relfilenode`` (also produced by ``TRUNCATE``,
which the view maintains, ``VACUUM FULL`` and ``CLUSTER``) or a new ``xmin`` of
the column's ``pg_attribute`` row (reset by freezing and by a restore), so
neither can be part of a signature without reporting drift for changes that
alter nothing. ``apply_schema_ddl`` marks the views reading a table such a
script rewrites as drifted instead.

The result is a tuple of canonical lines the manager hashes into the signature.
"""

from __future__ import annotations

from typing import Any, List, Sequence, Set, Tuple

# Every overload of the functions named, and what they call: the functions a
# ``BEGIN ATOMIC`` body or default depends on, an aggregate's support functions
# and the functions of the operators used (all recorded in pg_depend). The
# definition is ``pg_get_functiondef``, which renders a bound body as text
# (the stored node tree carries OIDs and a version-specific format); an
# aggregate has none: its pg_aggregate row (initial states, support functions,
# kind, sort operator) is part of the line, and its support functions are rows
# of their own.
_FUNCTIONS_SQL = """
WITH RECURSIVE fn(oid) AS (
    SELECT p.oid
    FROM unnest(%s::text[], %s::text[]) AS x(sch, nm)
    JOIN pg_catalog.pg_namespace n ON n.nspname = x.sch
    JOIN pg_catalog.pg_proc p ON p.pronamespace = n.oid AND p.proname = x.nm
  UNION
    SELECT nxt.oid
    FROM fn
    CROSS JOIN LATERAL (
        SELECT d.refobjid AS oid FROM pg_catalog.pg_depend d
        WHERE d.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass AND d.objid = fn.oid
          AND d.refclassid = 'pg_catalog.pg_proc'::pg_catalog.regclass
        UNION ALL
        SELECT o.oprcode::pg_catalog.oid FROM pg_catalog.pg_depend d
        JOIN pg_catalog.pg_operator o ON o.oid = d.refobjid
        WHERE d.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass AND d.objid = fn.oid
          AND d.refclassid = 'pg_catalog.pg_operator'::pg_catalog.regclass AND o.oprcode::pg_catalog.oid <> 0
    ) AS nxt
)
SELECT n.nspname, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid),
       pg_catalog.pg_get_function_result(p.oid), p.prokind::text, p.provolatile::text, p.proparallel::text,
       p.proisstrict, p.prosecdef, p.proleakproof, p.proretset, l.lanname::text, p.proconfig::text,
       CASE WHEN p.prokind IN ('f', 'p') THEN pg_catalog.pg_get_functiondef(p.oid) END,
       ag.agginitval, ag.aggminitval, ag.aggkind::text, ag.aggnumdirectargs, ag.aggfinalmodify::text,
       ag.aggmfinalmodify::text, ag.aggfinalextra, ag.aggmfinalextra,
       pg_catalog.format_type(ag.aggtranstype, NULL), pg_catalog.format_type(ag.aggmtranstype, NULL),
       ag.aggtransfn::text, ag.aggfinalfn::text, ag.aggcombinefn::text, ag.aggserialfn::text,
       ag.aggdeserialfn::text, ag.aggmtransfn::text, ag.aggminvtransfn::text, ag.aggmfinalfn::text,
       ag.aggsortop::pg_catalog.regoperator::text,
       ARRAY(SELECT d.refobjid FROM pg_catalog.pg_depend d
             WHERE d.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass AND d.objid = p.oid
               AND d.refclassid = 'pg_catalog.pg_type'::pg_catalog.regclass)
FROM (SELECT oid FROM fn) u
JOIN pg_catalog.pg_proc p ON p.oid = u.oid
LEFT JOIN pg_catalog.pg_aggregate ag ON ag.aggfnoid = p.oid
JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
JOIN pg_catalog.pg_language l ON l.oid = p.prolang
WHERE n.nspname <> 'pg_catalog'
ORDER BY n.nspname, p.proname, 3
"""

# Enum types reachable from the columns of the tables given and from the
# ``seed`` types (the user types each followed function depends on: its
# arguments, result, defaults and bound body, as ``pg_depend`` records them): through
# domains, arrays, ranges, multiranges and composite members. ``rngmultitypid``
# exists from PostgreSQL 14 and is read through ``to_jsonb`` so that the text
# parses on older servers, where no multirange type exists.
_ENUM_LABELS_SQL = """
WITH RECURSIVE tbl(oid) AS (
    SELECT c.oid
    FROM unnest(%s::text[], %s::text[]) AS x(sch, rel)
    JOIN pg_catalog.pg_namespace n ON n.nspname = x.sch
    JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid AND c.relname = x.rel
),
ty(oid) AS (
    SELECT a.atttypid
    FROM pg_catalog.pg_attribute a JOIN tbl ON a.attrelid = tbl.oid
    WHERE a.attnum > 0 AND NOT a.attisdropped
  UNION
    SELECT unnest(%s::pg_catalog.oid[])
  UNION
    SELECT nxt.oid
    FROM ty JOIN pg_catalog.pg_type t ON t.oid = ty.oid
    CROSS JOIN LATERAL (
        SELECT t.typbasetype AS oid WHERE t.typtype = 'd'
        UNION ALL SELECT t.typelem WHERE t.typcategory = 'A' AND t.typelem <> 0
        UNION ALL SELECT rg.rngsubtype FROM pg_catalog.pg_range rg WHERE t.typtype = 'r' AND rg.rngtypid = t.oid
        UNION ALL SELECT rg.rngtypid FROM pg_catalog.pg_range rg
            WHERE t.typtype = 'm' AND (pg_catalog.to_jsonb(rg) ->> 'rngmultitypid')::pg_catalog.oid = t.oid
        UNION ALL SELECT fa.atttypid FROM pg_catalog.pg_attribute fa
            WHERE t.typtype = 'c' AND t.typrelid <> 0 AND fa.attrelid = t.typrelid
              AND fa.attnum > 0 AND NOT fa.attisdropped
    ) AS nxt
    WHERE nxt.oid <> 0
)
SELECT n.nspname, t.typname,
       pg_catalog.array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
FROM (SELECT oid FROM ty) u
JOIN pg_catalog.pg_type t ON t.oid = u.oid AND t.typtype = 'e'
JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
JOIN pg_catalog.pg_enum e ON e.enumtypid = t.oid
GROUP BY n.nspname, t.typname
ORDER BY n.nspname, t.typname
"""

# The position of every column of the tables among the live ones, and the expression of
# every stored generated column. Names, types and keys of the columns are
# already hashed from the introspected schema, but two columns of one type that
# swap names (three renames) change what the view reads and nothing else. The
# rank survives writes, TRUNCATE, VACUUM FULL, CLUSTER and the drop of a later
# column; unlike attnum it also survives a dump and restore, which numbers the
# live columns afresh. The expression is read here and not from the
# introspected schema, which holds only the tables the search_path shows, by
# bare name.
_COLUMNS_SQL = """
SELECT n.nspname, c.relname, a.attname,
       pg_catalog.row_number() OVER (PARTITION BY c.oid ORDER BY a.attnum),
       CASE WHEN a.attgenerated = 's' THEN pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) END
FROM unnest(%s::text[], %s::text[]) AS x(sch, rel)
JOIN pg_catalog.pg_namespace n ON n.nspname = x.sch
JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid AND c.relname = x.rel
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_catalog.pg_attrdef ad ON ad.adrelid = c.oid AND ad.adnum = a.attnum AND a.attgenerated = 's'
ORDER BY n.nspname, c.relname, 4
"""

# The catalog deparsers (pg_get_functiondef, pg_get_function_result,
# pg_get_expr, format_type, regproc/regoperator output) qualify a name only
# when the caller's search_path cannot see it: the text would then differ from
# one session to the next. The evidence is read with only pg_catalog visible
# (pg_temp last, so that a temporary object never shadows), so that every user
# name is qualified.
_FIXED_SEARCH_PATH = "pg_catalog, pg_temp"


def result_evidence(
    cur: Any,
    tables: Sequence[Tuple[str, str]],
    functions: Sequence[Tuple[str, str]],
    *,
    transaction_local: bool,
) -> Tuple[str, ...]:
    """Canonical evidence lines for ``tables`` ((schema, name) of the base
    tables) and the user ``functions`` ((schema, name), outside ``pg_catalog``)
    of one view, read on ``cur``. The lines change when an enum a column or a
    followed function uses is relabelled, a function is redefined or a stored
    generated column gets a new expression, and only then. They do not depend
    on the session's search_path.

    The path is changed for the reads and put back, and the caller's own state
    must come back exactly as found: with ``transaction_local`` (every case but
    an idle autocommit connection) it is set and restored with
    ``set_config(.., true)``, so a caller's ``SET LOCAL`` and ``SET`` both
    survive and end as they would have. On an idle autocommit connection a
    transaction-local setting would end with its own statement, so the session
    value is changed and restored; if a query fails there, it is put back
    before the error propagates (in a transaction, the rollback does it)."""
    cur.execute("SELECT pg_catalog.current_setting('search_path')")
    caller_path = cur.fetchone()[0]
    set_path = _set_path_sql(transaction_local)
    cur.execute(set_path, (_FIXED_SEARCH_PATH,))
    try:
        lines = _evidence_lines(cur, tables, functions)
    except BaseException:
        if not transaction_local:
            try:
                cur.execute(set_path, (caller_path,))
            except Exception:  # the connection is gone: the query's error is the one to raise
                pass
        raise
    cur.execute(set_path, (caller_path,))
    return lines


def _set_path_sql(transaction_local: bool) -> str:
    return f"SELECT pg_catalog.set_config('search_path', %s, {'true' if transaction_local else 'false'})"


def _evidence_lines(
    cur: Any,
    tables: Sequence[Tuple[str, str]],
    functions: Sequence[Tuple[str, str]],
) -> Tuple[str, ...]:
    lines: List[str] = []
    schemas = [s for s, _ in tables]
    names = [n for _, n in tables]
    seed: Set[int] = set()
    if functions:
        cur.execute(_FUNCTIONS_SQL, ([s for s, _ in functions], [n for _, n in functions]))
        for *definition, dependent_types in cur.fetchall():
            lines.append("fn:" + repr(tuple(definition)))
            seed.update(int(t) for t in dependent_types)
    if tables or seed:
        cur.execute(_ENUM_LABELS_SQL, (schemas, names, sorted(seed)))
        for schema, typ, labels in cur.fetchall():
            lines.append(f"enum:{schema}.{typ}:{list(labels)!r}")
    if tables:
        cur.execute(_COLUMNS_SQL, (schemas, names))
        for schema, rel, column, position, expression in cur.fetchall():
            lines.append(f"column:{schema}.{rel}.{column}:{position}")
            if expression is not None:
                lines.append(f"generated:{schema}.{rel}.{column}:{expression}")
    return tuple(lines)
