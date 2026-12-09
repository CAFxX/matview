"""MySQL/MariaDB maintenance triggers, shared by every view of a base table.

Why. A statement that fires triggers which read the table (every recompute,
group-scoped and full-refresh body) opens one more instance of that table per
such trigger, and the server parses all triggers of the table for each
instance. With one set of triggers per view, parsed trigger memory per session
therefore grows with the square of the number of views on one table (measured
on MySQL 8.4, one ``UPDATE``, 20 opted-in float views: 1.27 GiB; MariaDB 11.8:
0.68 GiB of resident memory), and every pooled connection keeps its own copy.
With one trigger per (table, timing, event) that runs every view's block, the
number of instances stays constant and memory grows with the total body size.

What a view stores. The generator still emits, per view, one standalone
``CREATE TRIGGER`` per (table, timing, event) (an offline script of a single
view is valid on its own). The catalog records those texts; the installed
object is the shared trigger named by `shared_trigger_name`, whose body runs
each recorded view's body as a nested ``BEGIN ... END`` block, views in the
order of their names. A registration or a drop is a rebuild of the named
shared triggers from the catalog (`sync_shared_triggers`), so the catalog alone
decides what is installed and a rebuild is idempotent.

Ownership. A shared trigger belongs to exactly one catalog: its name is
derived from the catalog table's name (`trigger_namespace`), which no other
catalog has, and a rebuild only touches the triggers it names. A catalog entry
records trigger DDLs only while the view's objects exist (the manager records
them after creating the tables and clears them before dropping them), so a
rebuild never installs the block of a view whose registration crashed before
its tables existed, or whose drop removed them.

Swapping a shared trigger. MariaDB replaces it atomically (``CREATE OR
REPLACE TRIGGER``, the old trigger kept when the new one is rejected). MySQL
has no such statement, so the swap fails closed: a guard trigger
(`guard_trigger_name`), a ``BEFORE`` trigger that fires first and raises
SQLSTATE 45000, is created, then the old trigger is dropped, the new one
created and the guard dropped. Each statement takes the exclusive metadata lock
on the table, which waits for every open transaction that used the table
(readers of the table included) and holds back new ones meanwhile, so a write sees
the old trigger, the guard or the new trigger, never none: a write during the
swap fails (and can be retried) instead of running unmaintained, and a swap
interrupted by a lost connection leaves the guard, failing every write until
a rebuild of that trigger (`repair_view()`) completes it. No table lock is
taken, so readers of materialized views never delay a swap. A new definition
the server rejects restores the old trigger.

Concurrent rebuilds are serialized by the caller (a named lock); this module
only reads the catalog entries it is given.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Collection, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

import sqlglot.errors
from sqlglot import TokenType

from .bound_sql import BoundSQL, Slot, bound_sql
from .dialects.base import bounded_identifier
from .engines import Dialect
from .sql_frontend import _tokenize_sql, build_drop_sql, quote_sql_identifier

Execute = Callable[[Any, BoundSQL, Sequence[Any]], Any]

_TIMINGS = frozenset({"BEFORE", "AFTER"})
_EVENTS = frozenset({"INSERT", "UPDATE", "DELETE"})
_NO_SUCH_TABLE = 1146  # ER_NO_SUCH_TABLE
_CATALOG_SUFFIX = "catalog"


class RowTrigger(NamedTuple):
    """One view's contribution to a shared trigger, parsed from its standalone DDL."""

    timing: str  # BEFORE | AFTER
    event: str  # INSERT | UPDATE | DELETE
    table: str  # the table reference as the DDL wrote it (quoted as written)
    body: str  # the ``BEGIN ... END`` compound statement


def _is_word(ddl: str, token: Any, word: str) -> bool:
    return ddl[token.start] not in "`'\"" and str(token.text).upper() == word


@lru_cache(maxsize=4096)
def parse_row_trigger(ddl: str) -> RowTrigger:
    """The (timing, event, table, body) of a generated ``CREATE TRIGGER ... FOR EACH ROW BEGIN ... END``.

    Read from sqlglot tokens (string literals, quoted names and comments cannot
    be mistaken for keywords). Any other shape raises ``ValueError``: a trigger
    that cannot be shared must never be installed unshared.
    """
    try:
        toks = _tokenize_sql(ddl, read="mysql", commands=False)
    except sqlglot.errors.TokenError as exc:
        raise ValueError(f"MySQL trigger could not be tokenized: {exc}") from exc
    n = len(toks)
    if n < 10 or toks[0].token_type != TokenType.CREATE:
        raise ValueError(f"not a CREATE TRIGGER statement: {ddl[:80]!r}")
    # ``CREATE [DEFINER = user] TRIGGER``: the server's own text has a DEFINER.
    kw = next((k for k in range(1, min(n, 12)) if toks[k].token_type == TokenType.TRIGGER), None)
    if kw is None:
        raise ValueError(f"not a CREATE TRIGGER statement: {ddl[:80]!r}")
    i = kw + 1
    while i < n and not (str(toks[i].text).upper() in _TIMINGS and ddl[toks[i].start] not in "`'\""):
        i += 1
    # name tokens are toks[kw + 1:i]; timing, event, ON, table..., FOR, EACH, ROW, BEGIN
    if i + 3 >= n or i == kw + 1:
        raise ValueError(f"malformed CREATE TRIGGER header: {ddl[:80]!r}")
    timing = str(toks[i].text).upper()
    event = str(toks[i + 1].text).upper()
    if event not in _EVENTS or not _is_word(ddl, toks[i + 2], "ON"):
        raise ValueError(f"malformed CREATE TRIGGER header: {ddl[:80]!r}")
    j = i + 3
    first = j
    while j < n and toks[j].token_type != TokenType.FOR:
        j += 1
    if j == first or j + 2 >= n:
        raise ValueError(f"malformed CREATE TRIGGER table: {ddl[:80]!r}")
    table = ddl[toks[first].start : toks[j - 1].end + 1]
    if not (_is_word(ddl, toks[j + 1], "EACH") and _is_word(ddl, toks[j + 2], "ROW")):
        raise ValueError(f"not a row-level trigger: {ddl[:80]!r}")
    if j + 3 >= n or toks[j + 3].token_type != TokenType.BEGIN:
        raise ValueError(f"trigger body is not a BEGIN ... END block: {ddl[:80]!r}")
    last = n - 1
    while last > j + 3 and toks[last].token_type == TokenType.SEMICOLON:
        last -= 1
    if toks[last].token_type != TokenType.END or last == j + 3:
        raise ValueError(f"trigger body does not end with END: {ddl[-80:]!r}")
    return RowTrigger(timing, event, table, ddl[toks[j + 3].start : toks[last].end + 1])


def table_parts(table: str) -> Tuple[Optional[str], str]:
    """``(schema or None, name)`` of a table reference written in a trigger header."""
    names = [str(t.text) for t in _tokenize_sql(table, read="mysql", commands=False) if t.token_type != TokenType.DOT]
    if not names or len(names) > 2:
        raise ValueError(f"unexpected table reference {table!r}")
    return (names[0], names[1]) if len(names) == 2 else (None, names[0])


def _case_proof(name: str) -> str:
    """``name`` lower-cased, with a short hash of its exact spelling when that had upper case.

    Trigger names are compared without case, table and catalog names may not be."""
    return name.lower() if name == name.lower() else f"{name.lower()}_{hashlib.sha1(name.encode()).hexdigest()[:6]}"


def trigger_namespace(catalog_table: str) -> str:
    """The name prefix of the shared triggers of the catalog ``catalog_table``.

    Derived from the catalog's own name (``<object_prefix>catalog``, or
    ``matview_catalog`` for the empty prefix), never from a default two
    catalogs could share: distinct catalogs get distinct prefixes.
    """
    if not catalog_table.endswith(_CATALOG_SUFFIX):
        raise ValueError(f"not a matview catalog table name: {catalog_table!r}")
    stem = catalog_table[: -len(_CATALOG_SUFFIX)]
    # The catalog's hash makes the split between prefix and table unambiguous
    # (``x_`` + ``y_trgs_z`` vs ``x_trgs_y_`` + ``z``).
    tag = hashlib.sha1(catalog_table.encode()).hexdigest()[:4]
    return f"{stem.lower() if stem == stem.lower() else _case_proof(stem) + '_'}{tag}_"


def shared_trigger_name(catalog_table: str, trigger: RowTrigger) -> str:
    """The shared trigger a block belongs to: one per (catalog, table, timing, event).

    Two views of one catalog on one table get the same name. A table name with
    upper-case letters carries a short hash of its exact spelling, so that
    names differing only in case stay distinct on servers that fold the case
    of trigger names, and a table of another schema never shares a name with
    one of the same name here.
    """
    schema, table = table_parts(trigger.table)
    written = table if schema is None else f"{schema}.{table}"
    suffix = "_" + trigger.timing[0].lower() + trigger.event[0].lower()
    return bounded_identifier(f"{trigger_namespace(catalog_table)}trgs_", _case_proof(written), suffix)


def guard_trigger_name(shared_name: str) -> str:
    """The guard trigger of a MySQL swap of ``shared_name`` (see the module docstring).

    Shared names end in ``_<timing><event>`` and have at most 62 characters,
    so guard names fit in 64 and never equal a shared name."""
    guard = f"{shared_name}_g"
    assert len(guard) <= 64, guard
    return guard


def _trigger_ddl(
    name: str,
    timing: str,
    event: str,
    table: str,
    body: str,
    *,
    precedes: Optional[str] = None,
    or_replace: bool = False,
) -> str:
    head = "CREATE OR REPLACE TRIGGER" if or_replace else "CREATE TRIGGER"
    order = f" PRECEDES {_q(precedes)}" if precedes else ""
    return f"{head} {_q(name)}\n{timing} {event} ON {table}\nFOR EACH ROW{order}\n{body};"


@dataclass(frozen=True)
class SharedTrigger:
    """What one shared trigger must run: the bodies of its views, in firing order."""

    name: str
    timing: str
    event: str
    table: str
    bodies: Tuple[str, ...]

    def ddl(self, precedes: Optional[str] = None, *, or_replace: bool = False) -> str:
        blocks = "\n".join(f"{b};" for b in self.bodies)
        return _trigger_ddl(
            self.name, self.timing, self.event, self.table, f"BEGIN\n{blocks}\nEND",
            precedes=precedes, or_replace=or_replace,
        )


def _q(name: str) -> str:
    return quote_sql_identifier(name, Dialect.MYSQL, allow_qualified=False)


def entry_triggers(catalog_table: str, entry: Mapping[str, Any]) -> List[Tuple[str, RowTrigger]]:
    """``(shared name, block)`` for every trigger DDL a catalog entry records, in recorded order."""
    return [(shared_trigger_name(catalog_table, rt), rt) for rt in map(parse_row_trigger, entry.get("trigger_ddls") or ())]


def shared_trigger_names(catalog_table: str, entry: Mapping[str, Any]) -> List[str]:
    """The installed trigger names of a view's DDLs (first occurrence order, no repeats)."""
    return list(dict.fromkeys(name for name, _ in entry_triggers(catalog_table, entry)))


def desired_triggers(catalog_table: str, catalog: Mapping[str, Mapping[str, Any]]) -> Dict[str, SharedTrigger]:
    """Every shared trigger the catalog calls for, views in name order."""
    blocks: Dict[str, List[RowTrigger]] = {}
    for view in sorted(catalog):
        for name, rt in entry_triggers(catalog_table, catalog[view]):
            blocks.setdefault(name, []).append(rt)
    out: Dict[str, SharedTrigger] = {}
    for name, items in blocks.items():
        head = items[0]
        out[name] = SharedTrigger(name, head.timing, head.event, head.table, tuple(rt.body for rt in items))
    return out


def missing_views(
    catalog_table: str, catalog: Mapping[str, Mapping[str, Any]], live_bodies: Mapping[str, str]
) -> Set[str]:
    """Views with a recorded block that its live shared trigger does not contain.

    ``live_bodies`` maps a lower-cased installed trigger name to its body. A
    trigger that is gone, was rebuilt without the view, or was edited out of
    band leaves the view unmaintained.
    """
    out: Set[str] = set()
    for view, entry in catalog.items():
        for name, rt in entry_triggers(catalog_table, entry):
            if rt.body not in live_bodies.get(name.lower(), ""):
                out.add(view)
                break
    return out


class _Live(NamedTuple):
    name: str
    timing: str
    event: str


def _live_triggers(cur: Any, execute: Execute, table: str) -> List[_Live]:
    schema, name = table_parts(table)
    execute(
        cur,
        bound_sql(
            "SELECT TRIGGER_NAME, ACTION_TIMING, EVENT_MANIPULATION FROM information_schema.TRIGGERS "
            "WHERE EVENT_OBJECT_SCHEMA = ", Slot.NEXT if schema else "DATABASE()", " AND EVENT_OBJECT_TABLE = ", Slot.NEXT,
            " ORDER BY ACTION_TIMING, EVENT_MANIPULATION, ACTION_ORDER",
        ),
        ([schema] if schema else []) + [name],
    )
    return [_Live(str(r[0]), str(r[1]).upper(), str(r[2]).upper()) for r in cur.fetchall()]


def original_body(cur: Any, name: str) -> str:
    """The ``BEGIN ... END`` body of an installed trigger, exactly as it was created.

    ``information_schema.TRIGGERS.ACTION_STATEMENT`` is not that text: it
    unescapes string literals (``'it''s'`` -> ``'it's'``, ``'a\\\\b'`` -> ``'a\\b'``), so
    neither a comparison with the generated body nor a re-creation may use it.
    ``SHOW CREATE TRIGGER`` returns the creation text verbatim.
    """
    cur.execute(f"SHOW CREATE TRIGGER {_q(name)}")
    row = cur.fetchone()
    if not row or not row[2]:
        raise RuntimeError(f"trigger {name} cannot be read back")
    return parse_row_trigger(str(row[2])).body


def original_bodies(cur: Any, names: Iterable[str]) -> Dict[str, str]:
    """``{lower-cased name: body}`` of the named installed triggers (those that cannot be read are left out)."""
    out: Dict[str, str] = {}
    for name in names:
        try:
            out[name.lower()] = original_body(cur, name)
        except Exception:  # gone, or no longer a BEGIN ... END row trigger: it holds no block of ours
            continue
    return out


def _precedes(live: Sequence[_Live], target: SharedTrigger, own: Set[str]) -> Optional[str]:
    """The first trigger of the table, event and ``AFTER`` timing that is not matview's own.

    A maintenance ``AFTER`` trigger must run before any user trigger: one that
    writes another source of a join view first would make the view count that
    change twice. User triggers created later run after it unless they ask to
    precede it, which the drift check reports.
    """
    if target.timing != "AFTER":
        return None
    return next(
        (t.name for t in live if t.timing == "AFTER" and t.event == target.event and t.name.lower() not in own),
        None,
    )


def _guard_ddl(guard: str, target: SharedTrigger, live: Sequence[_Live]) -> str:
    """A ``BEFORE`` trigger, first of the table's triggers for the event, that fails the write."""
    first_before = next((t.name for t in live if t.timing == "BEFORE" and t.event == target.event), None)
    shown = "".join(c for c in target.name if c.isalnum() or c == "_")  # a plain literal under any sql_mode
    message = f"matview {shown}: trigger swap; retry, or repair_view() if it persists"
    body = f"BEGIN\nSIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{message}';\nEND"
    return _trigger_ddl(guard, "BEFORE", target.event, target.table, body, precedes=first_before)


def _errno(exc: BaseException) -> Any:
    """The server error number (MariaDB Connector/Python: ``errno``; PyMySQL, mysqlclient: ``args[0]``)."""
    errno = getattr(exc, "errno", None)
    if isinstance(errno, int):
        return errno
    return getattr(exc, "args", (None,))[0] if getattr(exc, "args", None) else None


def schema_trigger_names(cur: Any) -> Set[str]:
    """The lower-cased names of every trigger of the current database."""
    cur.execute("SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()")
    return {str(r[0]).lower() for r in cur.fetchall()}


def sync_shared_triggers(
    cur: Any,
    execute: Execute,
    *,
    catalog_table: str,
    catalog: Mapping[str, Mapping[str, Any]],
    names: Collection[str],
    mariadb: bool,
) -> None:
    """Make each named shared trigger of ``catalog_table`` what ``catalog`` says.

    A name the catalog has no block for is removed (wherever it lives, e.g.
    on a table renamed out of band), with a stale guard. A trigger whose table
    no longer exists cannot be installed: the old one is removed and the views
    that read the table are reported by the drift check. Names are processed in
    order; each swap is atomic on MariaDB and guarded on MySQL (module docstring).
    """
    desired = desired_triggers(catalog_table, catalog)
    own = {n.lower() for n in desired} | {n.lower() for n in names}
    present = schema_trigger_names(cur)
    for name in sorted(set(names), key=str.lower):
        _sync_one(cur, execute, name, desired.get(name), present, own, mariadb)


def _drop(cur: Any, name: str) -> None:
    cur.execute(build_drop_sql("TRIGGER", name, dialect=Dialect.MYSQL, allow_qualified=False))


def _sync_one(
    cur: Any,
    execute: Execute,
    name: str,
    target: Optional[SharedTrigger],
    present: Set[str],
    own: Set[str],
    mariadb: bool,
) -> None:
    guard = guard_trigger_name(name)
    exists, guarded = name.lower() in present, guard.lower() in present
    if target is None:
        if exists:
            _drop(cur, name)
        if guarded:
            _drop(cur, guard)
        return
    live = _live_triggers(cur, execute, target.table)
    precedes = _precedes(live, target, own)
    if mariadb or not (exists or guarded):
        try:
            cur.execute(target.ddl(precedes, or_replace=mariadb))
        except Exception as exc:
            if _errno(exc) != _NO_SUCH_TABLE:
                raise
            if exists:
                _drop(cur, name)
        return
    old_body = original_body(cur, name) if exists else None
    if not guarded:
        try:
            cur.execute(_guard_ddl(guard, target, live))
        except Exception as exc:
            if _errno(exc) != _NO_SUCH_TABLE:
                raise
            _drop(cur, name)
            return
    if exists:
        _drop(cur, name)
    try:
        cur.execute(target.ddl(precedes))
    except Exception as exc:
        if _errno(exc) == _NO_SUCH_TABLE:
            # The table is gone (renamed with a stale guard on it): nothing to install or guard.
            _drop(cur, guard)
            return
        # The guard stays (writes fail) unless the old trigger is back. The trigger
        # list is read again: a PRECEDES target (another catalog's) may be gone.
        if old_body is not None:
            again = _precedes(_live_triggers(cur, execute, target.table), target, own)
            cur.execute(_trigger_ddl(name, target.timing, target.event, target.table, old_body, precedes=again))
            _drop(cur, guard)
        raise
    _drop(cur, guard)


def pending_ddls(
    catalog_table: str, catalog: Mapping[str, Mapping[str, Any]], view: str, trigger_ddls: Sequence[str]
) -> List[str]:
    """The shared triggers a registration of ``view`` with ``trigger_ddls`` would install (for a diff)."""
    entry = {"trigger_ddls": list(trigger_ddls)}
    desired = desired_triggers(catalog_table, {**{k: v for k, v in catalog.items() if k != view}, view: entry})
    return [desired[name].ddl() for name in shared_trigger_names(catalog_table, entry)]
