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
(`guard_trigger_name`), a ``BEFORE`` trigger that raises SQLSTATE 45000
(the failed statement is rolled back with what any trigger did), is created, then the old trigger is dropped, the new one
created and the guard dropped. Each statement takes the exclusive metadata lock
on the table, which waits for every open transaction that used the table
(readers of the table included) and holds back new ones meanwhile, so a write sees
the old trigger, the guard or the new trigger, never none: a write during the
swap fails (and can be retried) instead of running unmaintained, and a swap
interrupted by a lost connection leaves the guard, failing every write until
a rebuild of that trigger (`repair_view()`) completes it. No table lock is
taken, so readers of materialized views never delay a swap. A new definition
the server rejects restores the old trigger.

Session attributes. The server stores with a trigger the creating session's
``sql_mode``, ``character_set_client``, ``collation_connection``, the
database collation and the definer (``information_schema.TRIGGERS``; MySQL
8.4, MariaDB 10.11 to 12.3 store no other session state), and parses and runs
the body under them. A rebuild re-creates every view's block, so it must not
inherit them from whichever session runs it (``NO_BACKSLASH_ESCAPES`` changes
what ``'a\\b'`` means): every install runs under `pinned_session` (the
server's default ``sql_mode``, client character set utf8mb4, the database
collation for the connection; the session's own values restored after),
reads the trigger back and fails if any attribute differs. The definer cannot be pinned without extra privileges, so a rebuild
by another account fails before changing anything (`require_definer`).

Concurrent rebuilds are serialized by the caller (a named lock); this module
only reads the catalog entries it is given.
"""

from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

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
_NO_SUCH_TRIGGER = 1360  # ER_TRG_DOES_NOT_EXIST
# ER_REFERENCED_TRG_DOES_NOT_EXIST (MySQL, MariaDB): a PRECEDES target dropped by another session.
_PRECEDES_TARGET_GONE = frozenset({3011, 4031})
_SKIPPED_TABLE = 1684  # ER_WARN_I_S_SKIPPED_TABLE: information_schema skipped a table under concurrent DDL
_READ_ATTEMPTS = 20
_CATALOG_SUFFIX = "catalog"

# The server defaults (MySQL 8.4/9.x; MariaDB 10.11 to 12.3), under which the
# generated bodies are tested.
PINNED_SQL_MODE = {
    False: "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION",
    True: "STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_AUTO_CREATE_USER,NO_ENGINE_SUBSTITUTION",
}
PINNED_CHARSET = "utf8mb4"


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
    kw = next(
        (k for k in range(1, min(n, 12)) if toks[k].token_type == TokenType.TRIGGER),
        None,
    )
    if kw is None:
        raise ValueError(f"not a CREATE TRIGGER statement: {ddl[:80]!r}")
    i = kw + 1
    while i < n and not (
        str(toks[i].text).upper() in _TIMINGS and ddl[toks[i].start] not in "`'\""
    ):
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
    names = [
        str(t.text)
        for t in _tokenize_sql(table, read="mysql", commands=False)
        if t.token_type != TokenType.DOT
    ]
    if not names or len(names) > 2:
        raise ValueError(f"unexpected table reference {table!r}")
    return (names[0], names[1]) if len(names) == 2 else (None, names[0])


def _case_proof(name: str) -> str:
    """``name`` lower-cased, with a short hash of its exact spelling when that had upper case.

    Trigger names are compared without case, table and catalog names may not be."""
    return (
        name.lower()
        if name == name.lower()
        else f"{name.lower()}_{hashlib.sha1(name.encode()).hexdigest()[:6]}"
    )


def stored_catalog_name(catalog_table: str, lower_case_table_names: int) -> str:
    """The catalog table's name as the server stores and compares it.

    With ``lower_case_table_names`` 1 or 2 table names are compared without
    case, so ``MVX_catalog`` and ``mvx_catalog`` are one catalog and must own
    one set of shared triggers and one lock; with 0 they are two catalogs."""
    return catalog_table.lower() if lower_case_table_names else catalog_table


def trigger_namespace(catalog_table: str) -> str:
    """The name prefix of the shared triggers of the catalog ``catalog_table``.

    Derived from the catalog's own name (``<object_prefix>catalog``, or
    ``matview_catalog`` for the empty prefix; spelled as `stored_catalog_name`
    gives it), never from a default two catalogs could share: distinct
    catalogs get distinct prefixes.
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
    return bounded_identifier(
        f"{trigger_namespace(catalog_table)}trgs_", _case_proof(written), suffix
    )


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
    return (
        f"{head} {_q(name)}\n{timing} {event} ON {table}\nFOR EACH ROW{order}\n{body};"
    )


@dataclass(frozen=True)
class SharedTrigger:
    """What one shared trigger must run: the bodies of its views, in firing order."""

    name: str
    timing: str
    event: str
    table: str
    bodies: Tuple[str, ...]

    @property
    def body(self) -> str:
        blocks = "\n".join(f"{b};" for b in self.bodies)
        return f"BEGIN\n{blocks}\nEND"

    def ddl(
        self,
        precedes: Optional[str] = None,
        *,
        or_replace: bool = False,
        body: Optional[str] = None,
    ) -> str:
        """The ``CREATE TRIGGER`` of this trigger (``body``: another body in its place)."""
        return _trigger_ddl(
            self.name,
            self.timing,
            self.event,
            self.table,
            self.body if body is None else body,
            precedes=precedes,
            or_replace=or_replace,
        )


def _q(name: str) -> str:
    return quote_sql_identifier(name, Dialect.MYSQL, allow_qualified=False)


def entry_triggers(
    catalog_table: str, entry: Mapping[str, Any]
) -> List[Tuple[str, RowTrigger]]:
    """``(shared name, block)`` for every trigger DDL a catalog entry records, in recorded order."""
    return [
        (shared_trigger_name(catalog_table, rt), rt)
        for rt in map(parse_row_trigger, entry.get("trigger_ddls") or ())
    ]


def shared_trigger_names(catalog_table: str, entry: Mapping[str, Any]) -> List[str]:
    """The installed trigger names of a view's DDLs (first occurrence order, no repeats)."""
    return list(dict.fromkeys(name for name, _ in entry_triggers(catalog_table, entry)))


def desired_triggers(
    catalog_table: str, catalog: Mapping[str, Mapping[str, Any]]
) -> Dict[str, SharedTrigger]:
    """Every shared trigger the catalog calls for, views in name order."""
    blocks: Dict[str, List[RowTrigger]] = {}
    for view in sorted(catalog):
        for name, rt in entry_triggers(catalog_table, catalog[view]):
            blocks.setdefault(name, []).append(rt)
    out: Dict[str, SharedTrigger] = {}
    for name, items in blocks.items():
        head = items[0]
        out[name] = SharedTrigger(
            name, head.timing, head.event, head.table, tuple(rt.body for rt in items)
        )
    return out


class SessionAttributes(NamedTuple):
    """The session state the server stores with a trigger and parses and runs its body under (the definer aside)."""

    sql_mode: str
    character_set_client: str
    collation_connection: str
    database_collation: str


Account = Tuple[str, str]  # (user, host)


class InstalledTrigger(NamedTuple):
    body: Optional[
        str
    ]  # exactly as created; None: not a ``BEGIN ... END`` row trigger (edited out of band)
    attributes: SessionAttributes
    definer: Account


def block_drift(
    catalog_table: str,
    catalog: Mapping[str, Mapping[str, Any]],
    installed: Mapping[str, InstalledTrigger],
    pinned: SessionAttributes,
) -> Dict[str, str]:
    """``{view: status}`` for views whose recorded blocks their shared triggers do not run as installed.

    ``installed`` maps a lower-cased trigger name to the installed trigger.
    "triggers_missing": a trigger that is gone, was rebuilt without the view,
    or was edited out of band leaves the view unmaintained.
    "triggers_modified": the trigger runs the block under other session
    attributes than ``pinned`` (re-created out of band from another session),
    under which its literals and operators may mean something else.
    """
    out: Dict[str, str] = {}
    for view, entry in catalog.items():
        for name, rt in entry_triggers(catalog_table, entry):
            live = installed.get(name.lower())
            if live is None or live.body is None or rt.body not in live.body:
                out[view] = "triggers_missing"
                break
            if live.attributes != pinned:
                out[view] = "triggers_modified"
    return out


class _Live(NamedTuple):
    name: str
    timing: str
    event: str


def read_information_schema(
    cur: Any, execute: Execute, stmt: BoundSQL, params: Sequence[Any]
) -> List[Tuple[Any, ...]]:
    """The rows of an ``information_schema`` read that skipped no table.

    MariaDB skips a table whose metadata lock it cannot take at once (DDL on
    it in progress) when the reading session already holds locks, as every
    rebuild and drop does (named locks, the catalog read), and only warns
    (1684): a trigger list without that table would leave a dropped view's
    block in place or misplace a trigger. The read is repeated while it
    skips; after `_READ_ATTEMPTS` it fails.
    """
    for attempt in range(_READ_ATTEMPTS):
        execute(cur, stmt, params)
        rows = [tuple(r) for r in cur.fetchall()]
        cur.execute("SHOW WARNINGS")
        if not any(_int(w[1]) == _SKIPPED_TABLE for w in cur.fetchall() or ()):
            return rows
        time.sleep(
            0.005 * (attempt + 1)
        )  # the DDL holding the table usually ends within ms
    raise RuntimeError(
        f"information_schema.TRIGGERS skipped a table under concurrent DDL in {_READ_ATTEMPTS} reads; "
        "retry once that DDL has ended"
    )


def _live_triggers(cur: Any, execute: Execute, table: str) -> List[_Live]:
    schema, name = table_parts(table)
    rows = read_information_schema(
        cur,
        execute,
        bound_sql(
            "SELECT TRIGGER_NAME, ACTION_TIMING, EVENT_MANIPULATION FROM information_schema.TRIGGERS "
            "WHERE EVENT_OBJECT_SCHEMA = ",
            Slot.NEXT if schema else "DATABASE()",
            " AND EVENT_OBJECT_TABLE = ",
            Slot.NEXT,
            " ORDER BY ACTION_TIMING, EVENT_MANIPULATION, ACTION_ORDER",
        ),
        ([schema] if schema else []) + [name],
    )
    return [_Live(str(r[0]), str(r[1]).upper(), str(r[2]).upper()) for r in rows]


def _split_account(text: str) -> Account:
    """``(user, host)`` of ``user@host`` as ``CURRENT_USER()`` returns it, or of a
    ``DEFINER`` clause (each part quoted with backticks or quotes, quotes doubled)."""
    text = text.strip()
    if not text or text[0] not in "`'\"":
        user, sep, host = text.rpartition("@")
        if not sep:
            raise ValueError(f"not an account: {text!r}")
        return user, host
    parts: List[str] = []
    i = 0
    while i < len(text) and len(parts) < 2:
        quote, j, buf = text[i], i + 1, []
        if quote not in "`'\"":
            buf.append(text[i:])
            j = len(text)
        while j < len(text):
            if text[j] == quote:
                if text[j + 1 : j + 2] != quote:
                    break
                j += 1
            buf.append(text[j])
            j += 1
        parts.append("".join(buf))
        i = j + 1
        if len(parts) == 1:
            if text[i : i + 1] != "@":
                raise ValueError(f"not an account: {text!r}")
            i += 1
    if len(parts) != 2 or i < len(text):
        raise ValueError(f"not an account: {text!r}")
    return parts[0], parts[1]


def _definer(statement: str) -> Account:
    """The ``DEFINER`` of a ``CREATE DEFINER = user@host TRIGGER`` text (``SHOW CREATE TRIGGER``)."""
    toks = _tokenize_sql(statement, read="mysql", commands=False)
    kw = next(
        (
            k
            for k in range(1, min(len(toks), 12))
            if toks[k].token_type == TokenType.TRIGGER
        ),
        None,
    )
    eq = next(
        (k for k in range(1, kw or 0) if toks[k].token_type == TokenType.EQ), None
    )
    if kw is None or eq is None or not _is_word(statement, toks[1], "DEFINER"):
        raise ValueError(f"no DEFINER clause: {statement[:80]!r}")
    return _split_account(statement[toks[eq].end + 1 : toks[kw].start])


def read_trigger(cur: Any, name: str) -> Optional[InstalledTrigger]:
    """The installed trigger ``name`` of the current database, None when there is none.

    From ``SHOW CREATE TRIGGER``, which names one trigger and returns its
    creation text verbatim. Not from ``information_schema.TRIGGERS``:
    ``ACTION_STATEMENT`` unescapes string literals (``'it''s'`` -> ``'it's'``,
    ``'a\\\\b'`` -> ``'a\\b'``), so neither a comparison with the generated body
    nor a re-creation may use it, and MariaDB may skip the table.
    """
    try:
        cur.execute(f"SHOW CREATE TRIGGER {_q(name)}")
    except Exception as exc:
        if _errno(exc) == _NO_SUCH_TRIGGER:
            return None
        raise
    row = cur.fetchone()
    if not row:
        return None
    statement = str(row[2])
    try:
        body: Optional[str] = parse_row_trigger(statement).body
    except ValueError:
        body = None
    return InstalledTrigger(
        body,
        SessionAttributes(*(str(v) for v in row[1:2] + row[3:6])),
        _definer(statement),
    )


def installed_triggers(cur: Any, names: Iterable[str]) -> Dict[str, InstalledTrigger]:
    """``{lower-cased name: trigger}`` of the named installed triggers (those that cannot be read are left out)."""
    out: Dict[str, InstalledTrigger] = {}
    for name in names:
        try:
            found = read_trigger(cur, name)
        except Exception:  # unreadable: it holds no block of ours
            continue
        if found is not None:
            out[name.lower()] = found
    return out


def guarded_names(cur: Any, names: Iterable[str]) -> List[str]:
    """The shared trigger names whose MySQL swap guard exists (an interrupted swap)."""
    return [n for n in names if read_trigger(cur, guard_trigger_name(n)) is not None]


def _precedes(
    live: Sequence[_Live], target: SharedTrigger, own: Set[str]
) -> Optional[str]:
    """The first trigger of the table, event and ``AFTER`` timing that is not matview's own.

    A maintenance ``AFTER`` trigger must run before any user trigger: one that
    writes another source of a join view first would make the view count that
    change twice. User triggers created later run after it unless they ask to
    precede it, which the drift check reports.
    """
    if target.timing != "AFTER":
        return None
    return next(
        (
            t.name
            for t in live
            if t.timing == "AFTER"
            and t.event == target.event
            and t.name.lower() not in own
        ),
        None,
    )


def _guard_ddl(guard: str, target: SharedTrigger) -> str:
    """A ``BEFORE`` trigger that fails every write of the event.

    It names no trigger to precede: one that another session drops meanwhile
    (another catalog's guard) would fail the swap (3011). Where it fires among
    the table's ``BEFORE`` triggers does not matter: the statement it fails is
    rolled back with what every trigger before it did."""
    shown = "".join(
        c for c in target.name if c.isalnum() or c == "_"
    )  # a plain literal under any sql_mode
    message = f"matview {shown}: trigger swap; retry, or repair_view() if it persists"
    body = f"BEGIN\nSIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{message}';\nEND"
    return _trigger_ddl(guard, "BEFORE", target.event, target.table, body)


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _errno(exc: BaseException) -> Any:
    """The server error number (MariaDB Connector/Python: ``errno``; PyMySQL, mysqlclient: ``args[0]``)."""
    errno = getattr(exc, "errno", None)
    if isinstance(errno, int):
        return errno
    return getattr(exc, "args", (None,))[0] if getattr(exc, "args", None) else None


_SESSION_STATE = (
    "SELECT @@SESSION.sql_mode, @@SESSION.character_set_client, @@SESSION.collation_connection, "
    "@@SESSION.character_set_results"
)


@contextmanager
def pinned_session(
    cur: Any, execute: Execute, mariadb: bool
) -> Iterator[SessionAttributes]:
    """Run the ``with`` body under the session attributes every shared trigger is installed under; yields them.

    ``sql_mode`` is the server default (`PINNED_SQL_MODE`), the client character
    set utf8mb4 and the connection collation the database's, as in every
    manager session (``MaterializedViewManager._ensure_catalog``) and so in the
    backfill that populates the views; the result character set stays the
    client's. The session's own values are restored after, also on error.
    """
    cur.execute(_SESSION_STATE)
    saved = list(cur.fetchone())

    def restore() -> None:
        execute(
            cur,
            bound_sql(
                "SET SESSION sql_mode = ",
                Slot.NEXT,
                ", character_set_client = ",
                Slot.NEXT,
                ", collation_connection = ",
                Slot.NEXT,
                ", character_set_results = ",
                Slot.NEXT,
            ),
            saved,
        )

    try:
        execute(
            cur,
            bound_sql("SET SESSION sql_mode = ", Slot.NEXT),
            [PINNED_SQL_MODE[mariadb]],
        )
        cur.execute(f"SET NAMES {PINNED_CHARSET}")
        cur.execute("SET SESSION collation_connection = @@collation_database")
        execute(
            cur,
            bound_sql("SET SESSION character_set_results = ", Slot.NEXT),
            [saved[3]],
        )
        cur.execute(
            "SELECT @@SESSION.sql_mode, @@SESSION.character_set_client, @@SESSION.collation_connection, "
            "@@SESSION.collation_database"
        )
        pinned = SessionAttributes(*(str(v) for v in cur.fetchone()))
        yield pinned
    except BaseException:
        try:
            restore()
        except (
            Exception
        ):  # the connection is gone: the original error is the one to report
            pass
        raise
    restore()


def pinned_attributes(cur: Any, mariadb: bool) -> SessionAttributes:
    """The attributes `pinned_session` installs under, read without changing the session (a
    ``SET`` can make a caller's implicit read transaction look open, so a read operation may not run one)."""
    cur.execute("SELECT @@SESSION.collation_database")
    collation = str(cur.fetchone()[0])
    return SessionAttributes(
        PINNED_SQL_MODE[mariadb], PINNED_CHARSET, collation, collation
    )


def _current_account(cur: Any) -> Account:
    cur.execute("SELECT CURRENT_USER()")
    return _split_account(str(cur.fetchone()[0]))


def _check_definer(name: str, found: InstalledTrigger, account: Account) -> None:
    if found.definer == account:
        return
    theirs, mine = "@".join(found.definer), "@".join(account)
    raise RuntimeError(
        f"the shared maintenance trigger {name} was created by {theirs}; rebuilding it as {mine} would run every "
        f"view's block in it with {mine}'s privileges. Nothing was changed. Register or drop this catalog's views on "
        f"that table as {theirs}, or have {theirs} drop them and register them again as {mine}."
    )


def require_definer(cur: Any, names: Iterable[str]) -> None:
    """Fail, before any change, if a named shared trigger or its guard has another definer than this session's account.

    A trigger's body runs with its definer's privileges, and re-creating it
    makes the rebuilding account its definer (naming another needs
    ``SET_ANY_DEFINER`` or ``SUPER``), so a rebuild must not silently change it.
    """
    account = _current_account(cur)
    for name in names:
        for n in (name, guard_trigger_name(name)):
            found = read_trigger(cur, n)
            if found is not None:
                _check_definer(n, found, account)


def _require_encodable(cur: Any, bodies: Iterable[str]) -> None:
    """The pinned ``character_set_client`` (utf8mb4) reads the bytes the driver sends: those
    of an ASCII text are the same in every client character set, others only in utf8mb4."""
    cur.execute("SELECT @@SESSION.character_set_client")
    charset = str(cur.fetchone()[0]).lower()
    if charset != PINNED_CHARSET and any(not b.isascii() for b in bodies):
        raise RuntimeError(
            f"the session's client character set is {charset}, and maintenance triggers with non-ASCII text are "
            f"installed as {PINNED_CHARSET}: nothing was changed; connect with charset {PINNED_CHARSET}"
        )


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
    order; each swap is atomic on MariaDB and guarded on MySQL, and runs under
    `pinned_session` (module docstring).
    """
    desired = desired_triggers(catalog_table, catalog)
    own = {n.lower() for n in desired} | {n.lower() for n in names}
    _require_encodable(cur, [desired[n].body for n in names if n in desired])
    account = _current_account(cur)
    with pinned_session(cur, execute, mariadb) as pinned:
        for name in sorted(set(names), key=str.lower):
            _sync_one(
                cur, execute, name, desired.get(name), own, mariadb, pinned, account
            )


def _drop(cur: Any, name: str) -> None:
    cur.execute(
        build_drop_sql("TRIGGER", name, dialect=Dialect.MYSQL, allow_qualified=False)
    )


def _create(
    cur: Any,
    execute: Execute,
    target: SharedTrigger,
    own: Set[str],
    live: Sequence[_Live],
    *,
    or_replace: bool = False,
    body: Optional[str] = None,
) -> None:
    """Create ``target`` (``body`` in its place), placed by `_precedes`.

    A ``PRECEDES`` target that another session dropped since ``live`` was read
    (another catalog's trigger) is no reason to fail: the list is read again."""
    for attempt in range(_READ_ATTEMPTS):
        try:
            cur.execute(
                target.ddl(
                    _precedes(live, target, own), or_replace=or_replace, body=body
                )
            )
            return
        except Exception as exc:
            if (
                _errno(exc) not in _PRECEDES_TARGET_GONE
                or attempt + 1 == _READ_ATTEMPTS
            ):
                raise
        live = _live_triggers(cur, execute, target.table)


def _verify(
    cur: Any, target: SharedTrigger, pinned: SessionAttributes, account: Account
) -> None:
    """Postcondition of an install: the server holds ``target`` with the pinned attributes."""
    got = read_trigger(cur, target.name)
    want = InstalledTrigger(target.body, pinned, account)
    if got != want:
        raise RuntimeError(
            f"the shared maintenance trigger {target.name} was installed as {got!r}, not as {want!r}; "
            "drop_view() and register_view() the views reading its table"
        )


def _sync_one(
    cur: Any,
    execute: Execute,
    name: str,
    target: Optional[SharedTrigger],
    own: Set[str],
    mariadb: bool,
    pinned: SessionAttributes,
    account: Account,
) -> None:
    guard = guard_trigger_name(name)
    old, stale_guard = read_trigger(cur, name), read_trigger(cur, guard)
    if target is None:
        if old is not None:
            _drop(cur, name)
        if stale_guard is not None:
            _drop(cur, guard)
        return
    for found in (old, stale_guard):
        if found is not None:
            _check_definer(name, found, account)
    live = _live_triggers(cur, execute, target.table)
    if mariadb or (old is None and stale_guard is None):
        try:
            _create(cur, execute, target, own, live, or_replace=mariadb)
        except Exception as exc:
            if _errno(exc) != _NO_SUCH_TABLE:
                raise
            if old is not None:
                _drop(cur, name)
            return
        _verify(cur, target, pinned, account)
        return
    if stale_guard is None:
        try:
            cur.execute(_guard_ddl(guard, target))
        except Exception as exc:
            if _errno(exc) != _NO_SUCH_TABLE:
                raise
            _drop(cur, name)
            return
    if old is not None:
        _drop(cur, name)
    try:
        _create(cur, execute, target, own, live)
    except Exception as exc:
        if _errno(exc) == _NO_SUCH_TABLE:
            # The table is gone (renamed with a stale guard on it): nothing to install or guard.
            _drop(cur, guard)
            return
        # The guard stays (writes fail) unless the old trigger is back.
        if old is not None and old.body is not None:
            _create(cur, execute, target, own, live, body=old.body)
            _drop(cur, guard)
        raise
    _verify(
        cur, target, pinned, account
    )  # failing, it leaves the guard: writes fail until a rebuild
    _drop(cur, guard)


def pending_ddls(
    catalog_table: str,
    catalog: Mapping[str, Mapping[str, Any]],
    view: str,
    trigger_ddls: Sequence[str],
) -> List[str]:
    """The shared triggers a registration of ``view`` with ``trigger_ddls`` would install (for a diff)."""
    entry = {"trigger_ddls": list(trigger_ddls)}
    desired = desired_triggers(
        catalog_table, {**{k: v for k, v in catalog.items() if k != view}, view: entry}
    )
    return [desired[name].ddl() for name in shared_trigger_names(catalog_table, entry)]
