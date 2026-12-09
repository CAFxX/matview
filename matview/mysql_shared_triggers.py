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
order of their names. A registration or a drop is a rebuild of the shared
triggers of the tables it touches from the catalog (`sync_table`), so the
catalog alone decides what is installed and a rebuild is idempotent. A rebuild
interrupted by a lost connection between the DROP and the CREATE leaves the
trigger missing: writes in between are not maintained until the next rebuild
restores the trigger (drift reports it as ``triggers_missing``; the affected
views are then re-registered).

Swapping a shared trigger. MySQL has no atomic ``CREATE OR REPLACE TRIGGER``:
the table is held with ``LOCK TABLES ... WRITE`` while the old trigger is
dropped and the new one created, so no write runs unmaintained in between (the
privilege is needed only when a trigger that already runs views is replaced; a
new definition that the server rejects restores the old one). MariaDB replaces
atomically and keeps the old trigger when the new one is rejected.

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
# Server errors of a missing LOCK TABLES / TRIGGER privilege.
_PRIVILEGE_ERRNOS = frozenset({1044, 1142, 1227})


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


def shared_trigger_name(object_prefix: str, trigger: RowTrigger) -> str:
    """The shared trigger a block belongs to: one per (prefix, table, timing, event).

    Two views on one table get the same name. A table name with upper-case
    letters carries a short hash of its exact spelling, so that names differing
    only in case stay distinct on servers that fold the case of trigger names,
    and a table of another schema never shares a name with one of the same
    name here.
    """
    schema, table = table_parts(trigger.table)
    written = table if schema is None else f"{schema}.{table}"
    stem = written.lower() if written == written.lower() else f"{written.lower()}_{hashlib.sha1(written.encode()).hexdigest()[:6]}"
    suffix = "_" + trigger.timing[0].lower() + trigger.event[0].lower()
    return bounded_identifier(f"{object_prefix or '__matview_'}trgs_", stem, suffix)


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


def entry_triggers(object_prefix: str, entry: Mapping[str, Any]) -> List[Tuple[str, RowTrigger]]:
    """``(shared name, block)`` for every trigger DDL a catalog entry records, in recorded order."""
    return [(shared_trigger_name(object_prefix, rt), rt) for rt in map(parse_row_trigger, entry.get("trigger_ddls") or ())]


def shared_trigger_names(object_prefix: str, entry: Mapping[str, Any]) -> List[str]:
    """The installed trigger names of a view's DDLs (first occurrence order, no repeats)."""
    return list(dict.fromkeys(name for name, _ in entry_triggers(object_prefix, entry)))


def desired_triggers(
    object_prefix: str, catalog: Mapping[str, Mapping[str, Any]], exclude: Optional[str] = None
) -> Dict[str, SharedTrigger]:
    """Every shared trigger the catalog calls for, views in name order, ``exclude`` left out."""
    blocks: Dict[str, List[RowTrigger]] = {}
    for view in sorted(catalog):
        if view == exclude:
            continue
        for name, rt in entry_triggers(object_prefix, catalog[view]):
            blocks.setdefault(name, []).append(rt)
    out: Dict[str, SharedTrigger] = {}
    for name, items in blocks.items():
        head = items[0]
        out[name] = SharedTrigger(name, head.timing, head.event, head.table, tuple(rt.body for rt in items))
    return out


def missing_views(
    object_prefix: str, catalog: Mapping[str, Mapping[str, Any]], live_bodies: Mapping[str, str]
) -> Set[str]:
    """Views with a recorded block that its live shared trigger does not contain.

    ``live_bodies`` maps a lower-cased installed trigger name to its body. A
    trigger that is gone, was rebuilt without the view, or was edited out of
    band leaves the view unmaintained.
    """
    out: Set[str] = set()
    for view, entry in catalog.items():
        for name, rt in entry_triggers(object_prefix, entry):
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


def sync_table(
    cur: Any,
    execute: Execute,
    *,
    table: str,
    wanted: Mapping[str, Optional[SharedTrigger]],
    own_names: Set[str],
    mariadb: bool,
) -> None:
    """Make the shared triggers named in ``wanted`` on ``table`` what the catalog says.

    ``wanted[name]`` is the trigger to install, or ``None`` to remove it.
    ``own_names`` (lower-cased) are all shared triggers of this catalog, which a
    ``PRECEDES`` clause must not name. Removing needs no lock. Replacing runs
    atomically on MariaDB; on MySQL under ``LOCK TABLES table WRITE`` (see the
    module docstring), restoring the old trigger when the new one is rejected.
    """
    live = _live_triggers(cur, execute, table)
    live_by_name = {t.name.lower(): t for t in live}
    for name, target in wanted.items():
        if target is None:
            if name.lower() in live_by_name:
                cur.execute(build_drop_sql("TRIGGER", name, dialect=Dialect.MYSQL, allow_qualified=False))
    installs = {n: t for n, t in wanted.items() if t is not None}
    if not installs:
        return
    if mariadb:
        for name, target in installs.items():
            cur.execute(target.ddl(_precedes(live, target, own_names | {name.lower()}), or_replace=True))
        return
    replacing = any(n.lower() in live_by_name for n in installs)
    if not replacing:
        for name, target in installs.items():
            cur.execute(target.ddl(_precedes(live, target, own_names | {name.lower()})))
        return
    try:
        cur.execute(f"LOCK TABLES {table} WRITE;")
    except Exception as exc:
        if getattr(exc, "args", (None,))[0] in _PRIVILEGE_ERRNOS:
            raise RuntimeError(
                f"replacing the shared maintenance trigger of {table} needs the LOCK TABLES privilege "
                f"(MySQL has no atomic CREATE OR REPLACE TRIGGER): {exc}"
            ) from exc
        raise
    try:
        for name, target in installs.items():
            old = live_by_name.get(name.lower())
            ddl = target.ddl(_precedes(live, target, own_names | {name.lower()}))
            old_body = original_body(cur, name) if old is not None else None
            if old is not None:
                cur.execute(build_drop_sql("TRIGGER", name, dialect=Dialect.MYSQL, allow_qualified=False))
            try:
                cur.execute(ddl)
            except Exception:
                if old is not None and old_body is not None:
                    cur.execute(
                        _trigger_ddl(
                            old.name, old.timing, old.event, table, old_body,
                            precedes=_precedes(live, target, own_names | {name.lower()}),
                        )
                    )
                raise
    finally:
        cur.execute("UNLOCK TABLES;")


def sync_view_triggers(
    cur: Any,
    execute: Execute,
    *,
    object_prefix: str,
    catalog: Mapping[str, Mapping[str, Any]],
    view: str,
    include: bool,
    mariadb: bool,
    only: Optional[Collection[str]] = None,
) -> None:
    """Rebuild the shared triggers ``view`` takes part in (just ``only``, when given), from ``catalog``.

    ``include`` False rebuilds them without the view (its catalog entry may
    still exist). Tables are processed in name order, each under one lock
    section, so concurrent rebuilds take table locks in one order.
    """
    selected = None if only is None else {n.lower() for n in only}
    desired = desired_triggers(object_prefix, catalog, exclude=None if include else view)
    own_names = {name.lower() for name in desired_triggers(object_prefix, catalog)}
    by_table: Dict[Tuple[str, str], Tuple[str, Dict[str, Optional[SharedTrigger]]]] = {}
    for name, rt in entry_triggers(object_prefix, catalog[view]):
        if selected is not None and name.lower() not in selected:
            continue
        schema, tname = table_parts(rt.table)
        key = ((schema or "").lower(), tname.lower())
        wanted = by_table.setdefault(key, (rt.table, {}))[1]
        wanted[name] = desired.get(name)
    for key in sorted(by_table):
        table, wanted = by_table[key]
        sync_table(cur, execute, table=table, wanted=wanted, own_names=own_names, mariadb=mariadb)


def pending_ddls(
    object_prefix: str, catalog: Mapping[str, Mapping[str, Any]], view: str, trigger_ddls: Sequence[str]
) -> List[str]:
    """The shared triggers a registration of ``view`` with ``trigger_ddls`` would install (for a diff)."""
    entry = {"trigger_ddls": list(trigger_ddls)}
    desired = desired_triggers(object_prefix, {**{k: v for k, v in catalog.items() if k != view}, view: entry})
    return [desired[name].ddl() for name in shared_trigger_names(object_prefix, entry)]
