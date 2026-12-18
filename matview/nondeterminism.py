"""Expressions whose value is not a function of the base-table rows.

A view that reads the clock, a random generator, the state of the calling
connection, a session variable or the session's time zone has no single
result a later read could be compared with, and a maintenance trigger would
freeze the writer's answer. ``first_nondeterministic_use`` finds the first such
expression of a view from its sqlglot AST (never from the text), per engine,
from the one catalog below.

SQLite's date and time functions read the clock (or the process time zone)
only for particular argument values, and an argument can be a stored value, so
they get an analysis of their own (``_SqliteClockAnalysis``): an argument that
can only be a number or text that is no clock keyword is safe; one that is
provably a keyword (also behind concatenation, casts and functions, or through
a VALUES list, derived table or CTE) is a definite read; anything else may
hold a keyword in the data and is reported apart (``DATA_DEPENDENT_CLOCK``).

A MySQL/MariaDB ``TIMESTAMP`` column is stored as an instant and converted to
the session's zone wherever it is used, so it is exact only while every use
gives the same answer in every zone (``_TimestampZoneAnalysis``).
"""

from __future__ import annotations

import enum
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot.dialects.sqlite import SQLite as _SQLiteDialect
from sqlglot.optimizer.scope import Scope, build_scope

from .engines import Dialect, EngineVersion, _sqlglot_dialect
from .scope_resolver import ScopeResolver, norm_type, numeric_type_family


class Kind(enum.Enum):
    """What an expression's value depends on, which fixes the advice given."""

    CLOCK = "the clock"
    RANDOM = "a random generator"
    CONNECTION_STATE = "the state of the calling connection"
    SESSION_VARIABLE = "a session variable"
    SESSION_SETTING = "a session setting (time_zone, block_encryption_mode, lc_time_names, default_week_format)"
    NON_DETERMINISTIC_FUNCTION = "a function the engine does not report as deterministic"
    DATA_DEPENDENT_CLOCK = "a stored value that may name the clock or the time zone"


# Rewrites of a session-dependent call that compute without the session's setting (a native test runs each).
_DAY_NAMES = "ELT(WEEKDAY(c) + 1, 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')"
_MONTH_NAMES = (
    "ELT(MONTH(c), 'January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', "
    "'October', 'November', 'December')"
)
_LOCALE_REMEDY = (
    f"write {_DAY_NAMES} for DAYNAME(c) and {_MONTH_NAMES} for MONTHNAME(c) (c a date or datetime), and in "
    "DATE_FORMAT keep to a literal format without %a %b %M %W (or compose the names the same way), or "
)
_SESSION_SETTING_REMEDIES = {
    "UNIX_TIMESTAMP": (
        "UNIX_TIMESTAMP is taken only of a TIMESTAMP column read directly from a base table (it returns the stored "
        "instant); for a DATETIME column c that holds UTC write TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', c), or "
    ),
    **dict.fromkeys(
        ("FROM_UNIXTIME", "UNIXTOTIME"),
        "write CAST(DATE_ADD('1970-01-01 00:00:00', INTERVAL c SECOND) AS DATETIME) instead of FROM_UNIXTIME(c), or ",
    ),
    "TIMESTAMP": (
        "A TIMESTAMP is converted to the zone of the session that evaluates it, so take the stored instant: "
        "UNIX_TIMESTAMP(c) > 1719828000 instead of c > '2024-07-01 10:00:00', "
        "DATE(TIMESTAMP('1970-01-01 00:00:00') + INTERVAL UNIX_TIMESTAMP(c) SECOND) instead of DATE(c) (the UTC "
        "date; likewise for HOUR, DATE_FORMAT, CAST and arithmetic), or keep a DATETIME column that holds UTC, or "
    ),
    **dict.fromkeys(("DAYNAME", "TIMETOSTR", "TIME_TO_STR"), _LOCALE_REMEDY),
    **dict.fromkeys(
        ("WEEK", "EXTRACT"),
        "give WEEK its mode, WEEK(c, 0) (what WEEK(c) returns while default_week_format is 0), and use "
        "WEEK(c, 0) for EXTRACT(WEEK FROM c), or ",
    ),
}


@dataclass(frozen=True)
class NondeterministicUse:
    """The first non-deterministic expression of a view."""

    text: str  # the expression as the engine's dialect spells it
    name: str  # upper-cased function or keyword
    kind: Kind

    @property
    def mitigation(self) -> str:
        if self.kind is Kind.CONNECTION_STATE:
            return (
                f"'{self.text}' reports the state of whichever connection calls it: have the writer store the "
                f"value in a column of the base table and select that column."
            )
        if self.kind is Kind.SESSION_VARIABLE:
            return (
                "A session variable holds a different value in the writer's and the reader's sessions: select "
                "a column of the base table (or a literal) instead."
            )
        if self.kind is Kind.SESSION_SETTING:
            return (
                "The result depends on a setting of the session that evaluates it (time_zone, block_encryption_mode, "
                "lc_time_names, default_week_format), which differs between the writer and a reader: "
                + _SESSION_SETTING_REMEDIES.get(self.name, "")
                + "have the writer store the converted value in a column."
            )
        if self.kind is Kind.NON_DETERMINISTIC_FUNCTION:
            return (
                f"SQLite does not list '{self.text}' as deterministic (PRAGMA function_list lacks SQLITE_DETERMINISTIC), "
                f"so the live view calls it again at every read: have the writer store the value in a column of the "
                f"base table and select that column; or, if the function depends on its arguments alone, register it "
                f"deterministic (sqlite3: create_function(name, narg, func, deterministic=True); APSW: "
                f"create_scalar_function(..., deterministic=True))."
            )
        if self.kind is Kind.DATA_DEPENDENT_CLOCK:
            return (
                "A time value or modifier read from the data reads the clock or the process time zone when it holds "
                "'now', 'subsec', 'subsecond', 'localtime' or 'utc'. Keep a keyword from reaching the function "
                f"(guard a stored time value: date({SQLITE_KEYWORD_GUARD.format(c='c')}) is NULL for a keyword (not one followed by a NUL byte) and unchanged for "
                "any other value, a number included; or declare the column INTEGER or REAL in a STRICT table), or accept "
                "the limitation to take the view with that one exception."
            )
        return "Pass timestamps or random values as explicit columns on the base table."


# The remedy for a stored time value that may hold a keyword: a number is never one (and appending to it
# would round a REAL to 15 digits), any text or blob gets a space SQLite's date parser ignores and no keyword
# has. A keyword followed by a NUL byte is not covered: the parser stops reading at the NUL (see TODO.md).
SQLITE_KEYWORD_GUARD = "CASE WHEN typeof({c}) IN ('integer', 'real') THEN {c} ELSE {c} || ' ' END"

# --- the catalog -------------------------------------------------------------
# Names are matched upper-cased against a call's name (an unmodelled call), the
# name sqlglot models it as (``CURDATE()`` is CURRENT_DATE) and its node class.
# One table per engine; the bare keywords of each are the calls that need no
# parentheses.

_CLOCK_KEYWORDS = frozenset({"CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME"})
_COMMON_CLOCK = frozenset({"NOW", "CLOCK_TIMESTAMP", "SYSDATE"}) | _CLOCK_KEYWORDS
_COMMON_RANDOM = frozenset({"RANDOM", "RAND", "UUID", "GEN_RANDOM_UUID"})

_MYSQL_CLOCK = _COMMON_CLOCK | frozenset({
    "CURDATE", "CURTIME", "LOCALTIME", "LOCALTIMESTAMP",
    "UTC_DATE", "UTC_TIME", "UTC_TIMESTAMP",
    "CURRENTDATE", "CURRENTTIME", "CURRENTTIMESTAMP", "UTCDATE", "UTCTIME", "UTCTIMESTAMP",  # sqlglot node classes
})
_MYSQL_RANDOM = _COMMON_RANDOM | frozenset({"UUID_SHORT", "UUID_V4", "UUID_V7", "SYS_GUID", "RANDOM_BYTES", "ENCRYPT"})
_MYSQL_CONNECTION_STATE = frozenset({
    "LAST_INSERT_ID", "ROW_COUNT", "FOUND_ROWS", "CONNECTION_ID", "ROLES_GRAPHML",
    "DATABASE", "SCHEMA", "CURRENT_SCHEMA", "CURRENTSCHEMA",
    "USER", "SESSION_USER", "SYSTEM_USER", "CURRENT_USER", "CURRENT_ROLE",
    "SESSIONUSER", "CURRENTUSER", "CURRENTROLE",
    "GET_LOCK", "RELEASE_LOCK", "RELEASE_ALL_LOCKS", "IS_FREE_LOCK", "IS_USED_LOCK",
    "SLEEP", "BENCHMARK", "MASTER_POS_WAIT", "SOURCE_POS_WAIT", "WAIT_FOR_EXECUTED_GTID_SET",
    "WAIT_UNTIL_SQL_THREAD_AFTER_GTIDS", "MASTER_GTID_WAIT", "BINLOG_GTID_POS",
    "PS_CURRENT_THREAD_ID", "PS_THREAD_ID", "NEXTVAL", "LASTVAL", "SETVAL", "NEXTVALUEFOR", "NEXT_VALUE_FOR",
})
# Depend on a session setting: time_zone (UNIX_TIMESTAMP() with no argument is the clock), block_encryption_mode,
# lc_time_names (day and month names: DAYNAME, MONTHNAME, DATE_FORMAT, which sqlglot models as TIME_TO_STR) and
# default_week_format (WEEK and EXTRACT(WEEK ...) without a mode). The generated triggers freeze the creator's
# sql_mode, character set and collation, the scale of `/` and AVG and the length of GROUP_CONCAT (the session pins), but
# not these.
_MYSQL_SESSION_SETTING = frozenset({
    "FROM_UNIXTIME", "UNIX_TIMESTAMP", "UNIXTOTIME", "AES_ENCRYPT", "AES_DECRYPT", "KDF",
    "DAYNAME", "TIMETOSTR", "TIME_TO_STR", "WEEK", "EXTRACT",
})
# The conversion sqlglot makes of a MySQL date format (%W -> %A, %M -> %B; %a and %b stay; %i -> %M is minutes)
# leaves exactly these specifiers for the weekday and month names that lc_time_names translates.
_NAME_SPECIFIERS = frozenset("abAB")
_MYSQL_LOCALE_AND_WEEK = frozenset({"DAYNAME", "TIMETOSTR", "TIME_TO_STR", "WEEK", "EXTRACT"})
# Reserved words a view can write without parentheses.
_MYSQL_BARE_KEYWORDS = frozenset({
    "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_USER", "LOCALTIME", "LOCALTIMESTAMP",
    "UTC_DATE", "UTC_TIME", "UTC_TIMESTAMP", "SESSION_USER", "SYSTEM_USER",
})

_POSTGRES_CLOCK = _COMMON_CLOCK
_POSTGRES_RANDOM = _COMMON_RANDOM

# Handled by the planner as NONDETERMINISTIC_EXPR: the PostgreSQL volatility check leaves these out.
POSTGRES_PLANNER_REFUSED_NAMES = _POSTGRES_CLOCK | _POSTGRES_RANDOM

_SQLITE_CONNECTION_STATE = frozenset({"CHANGES", "TOTAL_CHANGES", "LAST_INSERT_ROWID"})
_SQLITE_RANDOM = frozenset({"RANDOM", "RANDOMBLOB"})

_Catalog = Tuple[FrozenSet[str], FrozenSet[str], FrozenSet[str], FrozenSet[str], FrozenSet[str]]
# per engine: clock, random, connection state, session setting, bare keywords (clock or state, no parentheses)
_CATALOG: Dict[Dialect, _Catalog] = {
    Dialect.MYSQL: (
        _MYSQL_CLOCK, _MYSQL_RANDOM, _MYSQL_CONNECTION_STATE, _MYSQL_SESSION_SETTING, _MYSQL_BARE_KEYWORDS,
    ),
    Dialect.POSTGRES: (_POSTGRES_CLOCK, _POSTGRES_RANDOM, frozenset(), frozenset(), _CLOCK_KEYWORDS),
    Dialect.SQLITE: (_CLOCK_KEYWORDS, _SQLITE_RANDOM, _SQLITE_CONNECTION_STATE, frozenset(), _CLOCK_KEYWORDS),
}


def _call_names(node: sqlglot_exp.Expr) -> Set[str]:
    """Every upper-cased name ``node`` may be known by, or empty when it is no call."""
    if isinstance(node, sqlglot_exp.Anonymous):
        return {str(node.name).upper()}
    if isinstance(node, sqlglot_exp.Func):
        return {node.key.upper(), node.sql_name().upper()}
    return set()


def _argument_count(node: sqlglot_exp.Expr) -> int:
    """How many arguments a call is written with (an unmodelled call keeps its name in ``this``)."""
    listed = len(node.args.get("expressions") or ())
    return listed if isinstance(node, sqlglot_exp.Anonymous) else listed + (node.this is not None)


# MariaDB has the session setting block_encryption_mode from 11.x on (10.11 has none: AES is always
# AES-128-ECB there, so nothing varies), and takes the cipher mode of AES_ENCRYPT/AES_DECRYPT, and the key
# width of KDF, as an argument (11.2+): from that many arguments on the setting no longer shows in the
# result. MySQL has no such argument. Checked against live servers by a native test.
_MARIADB_SETTING_PINNED_AT = {"AES_ENCRYPT": 4, "AES_DECRYPT": 4, "KDF": 5}
_MARIADB_SETTING_FROM = 11


def _format_has_no_name(fmt: Optional[sqlglot_exp.Expr]) -> bool:
    """Whether ``fmt``, as sqlglot converts a MySQL date format, is a literal with no weekday or month name
    (``%%`` is a percent sign; unknown specifiers print their letter, so ``%A`` is refused too)."""
    # MySQL prints a literal of a view's text with its character set introducer (_utf8mb4'%Y-%m'), which sqlglot
    # leaves unconverted: its specifiers are MySQL's own, where %M and %W are the names (and %i the minutes).
    names = _NAME_SPECIFIERS
    while isinstance(fmt, (sqlglot_exp.Introducer, sqlglot_exp.Paren)):
        if isinstance(fmt, sqlglot_exp.Introducer):
            names, fmt = names | frozenset("MW"), fmt.args.get("expression")
        else:
            fmt = fmt.this
    if isinstance(fmt, sqlglot_exp.Concat) and all(isinstance(e, sqlglot_exp.Literal) and e.is_string for e in fmt.expressions):
        # Adjacent literals ('%Y' '-%m') or CONCAT of literals: one constant, which sqlglot leaves unconverted.
        names, text = names | frozenset("MW"), "".join(str(e.this) for e in fmt.expressions)
    elif isinstance(fmt, sqlglot_exp.Literal) and fmt.is_string:
        text = str(fmt.this)
    else:
        return False
    i = 0
    while i < len(text):
        if text[i] != "%":
            i += 1
            continue
        if text[i + 1:i + 2] == "%":
            i += 2
            continue
        i += 2 if text[i + 1:i + 2] == "-" else 1  # a flag of the converted format (%-m)
        if text[i:i + 1] in names:
            return False
        i += 1
    return True


def _setting_is_pinned(name: str, node: sqlglot_exp.Expr) -> bool:
    """Whether a call of a function that depends on lc_time_names or default_week_format is written so the
    setting cannot reach its value: a WEEK with its mode, an EXTRACT of another field, a date format that is a
    literal without day or month names."""
    if name == "WEEK":
        return node.args.get("mode") is not None or (isinstance(node, sqlglot_exp.Anonymous) and _argument_count(node) > 1)
    if name == "EXTRACT":
        unit = node.this
        return not (isinstance(unit, sqlglot_exp.Var) and str(unit.name).upper() == "WEEK")
    if name in ("TIMETOSTR", "TIME_TO_STR"):
        return _format_has_no_name(node.args.get("format"))
    return False


def _classify(
    name: str, node: sqlglot_exp.Expr, catalog: _Catalog, engine: Optional[EngineVersion] = None
) -> Optional[Kind]:
    clock, random, state, setting, _ = catalog
    if name in clock:
        return Kind.CLOCK
    if name in random:
        return Kind.RANDOM
    if name in state:
        # SQLite's connection-state calls take no argument, so a CTE with a column list named like one is no call.
        return Kind.CONNECTION_STATE
    if name in setting:
        # UNIX_TIMESTAMP() is the clock, UNIX_TIMESTAMP(x) converts in the session's zone.
        if name == "UNIX_TIMESTAMP" and _argument_count(node) == 0:
            return Kind.CLOCK
        if name in _MYSQL_LOCALE_AND_WEEK and _setting_is_pinned(name, node):
            return None
        if name in _MARIADB_SETTING_PINNED_AT and engine is not None and engine.is_mariadb and (
            engine.version[0] < _MARIADB_SETTING_FROM or _argument_count(node) >= _MARIADB_SETTING_PINNED_AT[name]
        ):
            return None
        return Kind.SESSION_SETTING
    return None


def _is_stored_epoch(call: sqlglot_exp.Expr, root: sqlglot_exp.Expr, schemas: Mapping[str, Any]) -> bool:
    """Whether ``call`` is ``UNIX_TIMESTAMP(c)`` of a TIMESTAMP column read directly from a base table: the
    server then returns the stored instant and no time zone takes part. A DATETIME, an expression, a generated
    column or a value passed through a derived table, CTE or alias may be converted in the session's zone, a
    set operation's result column gets another type, and a column that is itself a group key is grouped by the
    session's wall time (a DST zone folds two instants into one)."""
    if not isinstance(call, sqlglot_exp.Anonymous) or len(call.expressions) != 1:
        return False
    column = call.expressions[0].unnest()
    if not isinstance(column, sqlglot_exp.Column) or column.args.get("db"):
        return False
    # The resolver reads through derived tables and CTEs, and knows the tables of the view's own database only.
    derived = (s for s in root.find_all(sqlglot_exp.Subquery) if isinstance(s.parent, (sqlglot_exp.From, sqlglot_exp.Join)))
    if root.find(sqlglot_exp.CTE, sqlglot_exp.Lateral, sqlglot_exp.SetOperation) or any(derived) or any(
        table.args.get("db") for table in root.find_all(sqlglot_exp.Table)
    ):
        return False
    keys = (key.unnest() for group in root.find_all(sqlglot_exp.Group) for key in group.expressions)
    if any(isinstance(key, sqlglot_exp.Column) and key.name.lower() == column.name.lower() for key in keys):
        return False
    # In these clauses a bare name may be a select list's alias for something else.
    if not column.table and call.find_ancestor(sqlglot_exp.Group, sqlglot_exp.Having, sqlglot_exp.Order) and any(
        alias.alias.lower() == column.name.lower() for alias in root.find_all(sqlglot_exp.Alias)
    ):
        return False
    found = ScopeResolver(root, schemas).resolve(column)
    if not found.ok or found.column is None or found.column.generated:
        return False
    return norm_type(found.column.data_type).partition("(")[0].strip() == "TIMESTAMP"


def _use(node: sqlglot_exp.Expr, name: str, kind: Kind, dialect: Dialect) -> NondeterministicUse:
    return NondeterministicUse(node.sql(dialect=_sqlglot_dialect(dialect)), name, kind)


def _is_bare_word(node: sqlglot_exp.Expr) -> bool:
    return (
        isinstance(node, sqlglot_exp.Column)
        and not node.table
        and isinstance(node.this, sqlglot_exp.Identifier)
        and not node.this.args.get("quoted")
    )


def first_nondeterministic_use(
    sql: str, dialect: Dialect, schemas: Optional[Mapping[str, Any]] = None, engine: Optional[EngineVersion] = None
) -> Optional[NondeterministicUse]:
    """The first expression of ``sql`` whose value depends on the clock, a random
    generator, the calling connection or session (see ``Kind``), or None.

    ``schemas`` (lower-cased table name -> TableSchema) tells which columns are
    MySQL TIMESTAMPs and which stored values cannot be a clock keyword of SQLite's
    date functions; ``engine`` (MySQL dialect) tells
    MariaDB, whose AES and KDF calls can pin the setting or lack it, from MySQL. Names inside
    string literals and comments are not calls; a column that is named like a
    function is no call either."""
    read = _SQLiteRawCalls if dialect == Dialect.SQLITE else _sqlglot_dialect(dialect)
    try:
        root = sqlglot.parse_one(sql, read=read)
    except sqlglot.errors.SqlglotError:
        # sqlglot checks the arguments of the functions it models (ENCRYPT(x) lacks a passphrase): a call
        # written otherwise still is a call.
        try:
            root = sqlglot.parse_one(sql, read=read, error_level=sqlglot.ErrorLevel.IGNORE)
        except sqlglot.errors.SqlglotError:
            return None
    catalog = _CATALOG[dialect]
    bare = catalog[4]
    for node in root.walk():
        if isinstance(node, (sqlglot_exp.Parameter, sqlglot_exp.SessionParameter)) and dialect == Dialect.MYSQL:
            return _use(node, node.sql(dialect="mysql"), Kind.SESSION_VARIABLE, dialect)
        if _is_bare_word(node) and str(node.name).upper() in bare:
            # `UTC_DATE` and the like parse as columns where sqlglot does not model them.
            name = str(node.name).upper()
            return _use(node, name, _classify(name, node, catalog, engine) or Kind.CLOCK, dialect)
        for name in sorted(_call_names(node)):
            kind = _classify(name, node, catalog, engine)
            if name == "UNIX_TIMESTAMP" and kind is Kind.SESSION_SETTING and _is_stored_epoch(node, root, schemas or {}):
                continue
            if kind is not None:
                return _use(node, name, kind, dialect)
    if dialect == Dialect.SQLITE:
        return _SqliteClockAnalysis(root, schemas or {}).first_use()
    return None


def first_zone_dependent_timestamp_use(
    sql: str, schemas: Mapping[str, Any], engine: Optional[EngineVersion], aggregates_read_later: bool
) -> Optional[NondeterministicUse]:
    """The first use in ``sql`` (MySQL dialect) of a TIMESTAMP column whose result depends on the session's time
    zone, or None. ``aggregates_read_later``: the reader view computes the top-level query's HAVING and the
    expressions around its aggregates, in the reader's own zone, from the stored aggregate values."""
    mariadb = engine is not None and engine.is_mariadb
    root = sqlglot.parse_one(sql, read=_sqlglot_dialect(Dialect.MYSQL))
    if aggregates_read_later and isinstance(root, sqlglot_exp.Select):
        root = _stored_part(root)
    return _TimestampZoneAnalysis(root, schemas, mariadb).first_use()


def _stored_part(select: sqlglot_exp.Select) -> sqlglot_exp.Select:
    """``select`` with each projection and the HAVING that hold aggregate calls replaced by the calls: the
    values a maintenance statement stores."""

    def calls(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
        return [call for call in node.find_all(sqlglot_exp.AggFunc) if call.find_ancestor(sqlglot_exp.Select) is stored]

    stored = select.copy()
    projections: List[sqlglot_exp.Expr] = []
    for projection in stored.expressions:
        projections += calls(projection) or [projection]
    having = stored.args.get("having")
    if having is not None:
        projections += calls(having)
        stored.set("having", None)
    stored.set("expressions", projections)
    return stored


# --- MySQL/MariaDB TIMESTAMP and the session's time zone ----------------------


def _is_timestamp_type(data_type: str) -> bool:
    return norm_type(data_type).partition("(")[0].strip() == "TIMESTAMP"


def is_timestamp(column: Any) -> bool:
    """Whether the schema column is a TIMESTAMP (of any precision)."""
    return _is_timestamp_type(column.data_type)


def _timestamp_resolver(root: sqlglot_exp.Expr, schemas: Mapping[str, Any]) -> ScopeResolver:
    """Resolves a column through its scopes, derived tables and CTEs to the declared column it reads. A column of a
    set operation is taken as a TIMESTAMP when any arm's is (the arms of one that mixes types are judged apart)."""

    def common_type(types: List[str], has_null: bool) -> str:
        return next((t for t in types if _is_timestamp_type(t)), types[0])

    return ScopeResolver(root, {name.lower(): table for name, table in schemas.items()}, common_type=common_type)


class _Temporal(enum.IntEnum):
    """What an expression holds of a TIMESTAMP, ordered so that the more restrictive one wins."""

    INSTANT = 1  # a TIMESTAMP: stored and read back as the instant it is
    WALL = 2  # the session's wall time, a fixed shift away from an instant: only its order and distances are stable


_FIXED_UNITS = frozenset({
    "MICROSECOND", "SECOND", "MINUTE", "HOUR", "DAY", "WEEK", "SECOND_MICROSECOND", "MINUTE_MICROSECOND",
    "MINUTE_SECOND", "HOUR_MICROSECOND", "HOUR_SECOND", "HOUR_MINUTE", "DAY_MICROSECOND", "DAY_SECOND",
    "DAY_MINUTE", "DAY_HOUR",
})
# Nodes whose temporal operands stay where they are: clauses, truth values and row sources.
_ZONE_FREE_NODES = (
    sqlglot_exp.Select, sqlglot_exp.From, sqlglot_exp.Join, sqlglot_exp.Where, sqlglot_exp.Having,
    sqlglot_exp.Group, sqlglot_exp.CTE, sqlglot_exp.With, sqlglot_exp.Exists, sqlglot_exp.And,
    sqlglot_exp.Or, sqlglot_exp.Not, sqlglot_exp.Xor, sqlglot_exp.Count, sqlglot_exp.Second,
    sqlglot_exp.Length,
)
# Nodes that hand one operand's value (the first, ``this``) on unchanged.
_SAME_VALUE_NODES = (
    sqlglot_exp.Paren, sqlglot_exp.Alias, sqlglot_exp.AnyValue, sqlglot_exp.FirstValue, sqlglot_exp.LastValue,
    sqlglot_exp.NthValue, sqlglot_exp.Window, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls,
    sqlglot_exp.Order, sqlglot_exp.Ordered, sqlglot_exp.Subquery,
)
_COMPARISON_NODES = (
    sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.LT, sqlglot_exp.LTE,
    sqlglot_exp.NullSafeEQ, sqlglot_exp.NullSafeNEQ, sqlglot_exp.Between, sqlglot_exp.In, sqlglot_exp.Is,
)


class _ZoneDependent(Exception):
    def __init__(self, node: sqlglot_exp.Expr) -> None:
        super().__init__(node)
        self.node = node


class _TimestampZoneAnalysis:
    """The first use of a TIMESTAMP column whose result differs between sessions in different time zones.

    Passing a value on (projection, MIN/MAX, COALESCE, ...), comparing two of them, ordering and grouping
    them, and distances between them (TIMESTAMPDIFF in a fixed unit) give one answer in every fixed zone.
    Everything else converts the instant to a wall time or a string and is reported; so is any node not
    listed here. A named zone with a DST fold, where two instants share a wall time, is not judged here: only
    a view that ``copies_timestamps_only`` is the same there too and is maintained in UTC; any other is
    maintained in the writer's zone, so it follows a reader of that zone."""

    def __init__(self, root: sqlglot_exp.Expr, schemas: Mapping[str, Any], mariadb: bool) -> None:
        self.root = root
        self.mariadb = mariadb
        self.tables = {name.lower(): table for name, table in schemas.items()}
        self.timestamp_names = {
            column.name.lower() for table in self.tables.values() for column in table.columns.values()
            if is_timestamp(column)
        }
        self.resolver = _timestamp_resolver(root, schemas)
        # Names that derived tables and CTEs give to temporal values where the resolver cannot follow a column
        # (a ``*``, a recursive CTE): matched by name, so it over-approximates.
        self.aliases: Dict[str, _Temporal] = {}
        self._seen: Dict[int, Optional[_Temporal]] = {}
        self._active: Set[int] = set()

    def first_use(self) -> Optional[NondeterministicUse]:
        if not self.timestamp_names:
            return None
        try:
            # An alias is known only after its query was visited: repeat until no new one turns up.
            while True:
                known = dict(self.aliases)
                self._seen = {}
                self._visit(self.root)
                self._collect_aliases()
                if known == self.aliases:
                    break
            if self._shows_wall_time(self.root):
                raise _ZoneDependent(self.root)
        except _ZoneDependent as found:
            return _use(found.node, "TIMESTAMP", Kind.SESSION_SETTING, Dialect.MYSQL)
        return None

    def _shows_wall_time(self, query: sqlglot_exp.Expr) -> bool:
        """Whether a column of the view's result holds a wall time: the backing table would keep the writer's."""
        if isinstance(query, sqlglot_exp.SetOperation):
            return self._shows_wall_time(query.this) or self._shows_wall_time(query.expression)
        columns = self._arm(query)
        if columns is None:  # a ``*`` over a derived table or join: any wall time it may carry
            return _Temporal.WALL in self.aliases.values()
        return any(kind is _Temporal.WALL for kind, _ in columns)

    def _collect_aliases(self) -> None:
        for query in self.root.find_all(sqlglot_exp.Subquery, sqlglot_exp.CTE):
            alias = query.args.get("alias")
            names = [c.name for c in alias.columns] if isinstance(alias, sqlglot_exp.TableAlias) else []
            body: sqlglot_exp.Expr = query.this
            while isinstance(body, sqlglot_exp.SetOperation):
                body = body.this
            if not isinstance(body, sqlglot_exp.Select):
                continue
            for position, projection in enumerate(body.expressions):
                kind = self._visit(projection)
                name = names[position] if position < len(names) else projection.alias_or_name
                if kind is not None and name:
                    self.aliases[name.lower()] = max(kind, self.aliases.get(name.lower(), kind))

    def _column(self, column: sqlglot_exp.Column) -> Optional[_Temporal]:
        found = self.resolver.resolve(column)
        if found.ok and found.column is not None:
            return _Temporal.INSTANT if is_timestamp(found.column) else None
        if found.expr is not None:  # a derived table's or CTE's column that is an expression: what it holds
            return self._visit(found.expr)
        name = column.name.lower()
        fallback = _Temporal.INSTANT if name in self.timestamp_names else None
        return self.aliases.get(name, fallback)

    def _compare(self, node: sqlglot_exp.Expr, operands: Iterable[sqlglot_exp.Expr]) -> None:
        """Instants compare alike in every zone; an instant against anything else is converted first."""
        operands = list(operands)
        kinds = [self._visit(operand) for operand in operands]
        if not any(kinds):
            return
        for operand, kind in zip(operands, kinds):
            stable = isinstance(operand, (sqlglot_exp.Null, sqlglot_exp.Boolean))
            if kind is None and not stable:
                raise _ZoneDependent(node)

    def _value(self, node: sqlglot_exp.Expr, values: Iterable[sqlglot_exp.Expr]) -> Optional[_Temporal]:
        """The kind of a node that yields one of ``values``: mixed with another type, a TIMESTAMP is converted."""
        values = [v for v in values if not isinstance(v, sqlglot_exp.Null)]
        kinds = [self._visit(value) for value in values]
        temporal = [kind for kind in kinds if kind is not None]
        if temporal and len(temporal) != len(kinds):
            raise _ZoneDependent(node)
        return max(temporal, default=None)

    def _shift(self, node: sqlglot_exp.Expr, value: sqlglot_exp.Expr, unit: str) -> Optional[_Temporal]:
        if self._visit(value) is None:
            return None
        if unit not in _FIXED_UNITS:
            raise _ZoneDependent(node)
        return _Temporal.WALL

    def _visit(self, node: sqlglot_exp.Expr) -> Optional[_Temporal]:
        if id(node) not in self._seen:
            if id(node) in self._active:  # an expression that reads itself: judge it zone-dependent
                raise _ZoneDependent(node)
            self._active.add(id(node))
            try:
                self._seen[id(node)] = self._classify_node(node)
            finally:
                self._active.discard(id(node))
        return self._seen[id(node)]

    def _classify_node(self, node: sqlglot_exp.Expr) -> Optional[_Temporal]:
        if isinstance(node, sqlglot_exp.Column):
            return self._column(node)
        if isinstance(node, sqlglot_exp.SetOperation):
            return self._set_operation(node)
        if isinstance(node, sqlglot_exp.Case):
            return self._case(node)
        if isinstance(node, sqlglot_exp.If):
            self._visit(node.this)
            return self._value(node, [v for v in (node.args.get("true"), node.args.get("false")) if v is not None])
        if isinstance(node, (sqlglot_exp.Coalesce, sqlglot_exp.Greatest, sqlglot_exp.Least, sqlglot_exp.Max,
                             sqlglot_exp.Min)):
            return self._value(node, [node.this, *node.expressions])
        if isinstance(node, (sqlglot_exp.Lag, sqlglot_exp.Lead)):
            default = node.args.get("default")
            return self._value(node, [node.this] if default is None else [node.this, default])
        if isinstance(node, sqlglot_exp.Nullif):
            self._compare(node, [node.this, node.expression])
            kind = self._visit(node.this)
            return kind if kind is None or self.mariadb else _Temporal.WALL  # MySQL types the result DATETIME
        if isinstance(node, _COMPARISON_NODES):
            self._compare(node, node.iter_expressions())
            return None
        if isinstance(node, (sqlglot_exp.Add, sqlglot_exp.Sub)):
            operands = [node.this, node.expression]
            for interval, value in (operands, operands[::-1]):
                if isinstance(interval, sqlglot_exp.Interval):
                    return self._shift(node, value, str(interval.args.get("unit")).upper())
        if isinstance(node, (sqlglot_exp.DateAdd, sqlglot_exp.DateSub, sqlglot_exp.TimestampAdd)):
            return self._shift(node, node.this, str(node.args.get("unit") or "DAY").upper())
        if isinstance(node, sqlglot_exp.TimestampDiff):
            kinds = [self._visit(node.this), self._visit(node.expression)]
            if any(kinds) and (str(node.args.get("unit")).upper() not in _FIXED_UNITS or not all(kinds)):
                raise _ZoneDependent(node)
            return None
        if isinstance(node, sqlglot_exp.Join):
            self._join_by_name(node)
        kinds = [self._visit(child) for child in node.iter_expressions()]
        temporal = [kind for kind in kinds if kind is not None]
        if isinstance(node, sqlglot_exp.Select):
            return kinds[0] if len(node.expressions) == 1 else None
        if isinstance(node, _SAME_VALUE_NODES):
            return None if node.this is None else self._visit(node.this)
        if isinstance(node, sqlglot_exp.Distinct):
            return max(temporal, default=None)
        if not temporal or isinstance(node, _ZONE_FREE_NODES) or self._reads_instant(node, kinds):
            return None
        raise _ZoneDependent(node)

    def _reads_instant(self, node: sqlglot_exp.Expr, kinds: List[Optional[_Temporal]]) -> bool:
        """Whether ``node`` takes a TIMESTAMP and yields the same in every zone."""
        if isinstance(node, sqlglot_exp.Extract):
            return str(node.this).upper() in ("SECOND", "MICROSECOND")
        if not isinstance(node, sqlglot_exp.Anonymous):
            return False
        name = str(node.name).upper()
        # UNIX_TIMESTAMP of anything but a stored epoch is reported by the catalog above.
        return name in ("UNIX_TIMESTAMP", "MICROSECOND") or (name == "TIMEDIFF" and all(kinds))

    def _join_by_name(self, join: sqlglot_exp.Join) -> None:
        """USING and NATURAL JOIN compare same-named columns: a TIMESTAMP with another type is converted."""
        sources = [self.tables[t.name.lower()] for t in self.root.find_all(sqlglot_exp.Table) if t.name.lower() in self.tables]
        names = {identifier.name.lower() for identifier in join.args.get("using") or []}
        if str(join.args.get("method") or "").upper() == "NATURAL":
            names = {column.name.lower() for table in sources for column in table.columns.values()}
        for name in names:
            kinds = {is_timestamp(c) for table in sources for c in table.columns.values() if c.name.lower() == name}
            if len(kinds) > 1:
                raise _ZoneDependent(join)

    def _case(self, node: sqlglot_exp.Case) -> Optional[_Temporal]:
        branches = node.args.get("ifs") or []
        if node.this is not None:
            self._compare(node, [node.this, *(branch.this for branch in branches)])
        else:
            for branch in branches:
                self._visit(branch.this)
        default = node.args.get("default")
        return self._value(node, [b.args["true"] for b in branches] + ([] if default is None else [default]))

    def _set_operation(self, node: sqlglot_exp.SetOperation) -> Optional[_Temporal]:
        """The arms' columns are unified by position: a TIMESTAMP beside another type is converted."""
        arms = [self._arm(node.this), self._arm(node.expression)]
        for arm in (node.this, node.expression):
            self._visit(arm)
        left, right = arms
        if left is None or right is None or len(left) != len(right):
            raise _ZoneDependent(node)
        for (a_kind, a_null), (b_kind, b_null) in zip(left, right):
            if (a_kind is None) != (b_kind is None) and not (a_null or b_null):
                raise _ZoneDependent(node)
        return max((k for k, _ in (*left, *right) if k is not None), default=None) if len(left) == 1 else None

    def _arm(self, node: sqlglot_exp.Expr) -> Optional[List[Tuple[Optional[_Temporal], bool]]]:
        """(kind, is NULL) of each column of a set operation's arm; None if a ``*`` cannot be expanded."""
        while isinstance(node, (sqlglot_exp.SetOperation, sqlglot_exp.Subquery)):
            node = node.this
        if not isinstance(node, sqlglot_exp.Select):
            return None
        columns: List[Tuple[Optional[_Temporal], bool]] = []
        for projection in node.expressions:
            if not isinstance(projection, sqlglot_exp.Star):
                columns.append((self._visit(projection), isinstance(projection.unalias(), sqlglot_exp.Null)))
                continue
            source = node.args["from_"].this if node.args.get("from_") else None
            table = self.tables.get(source.name.lower()) if isinstance(source, sqlglot_exp.Table) else None
            if table is None or node.args.get("joins"):
                return None
            columns += [(_Temporal.INSTANT if is_timestamp(c) else None, False) for c in table.columns.values()]
        return columns


# The query clauses that compare rows; the value wrappers that hand a TIMESTAMP on unchanged.
_ROW_COMPARING_CLAUSES = ("distinct", "group", "having", "order", "limit", "offset", "qualify", "windows")
_COPYING_NODES = (sqlglot_exp.Alias, sqlglot_exp.Paren, sqlglot_exp.Coalesce)
# Calls that take no part in a conversion by the session's zone, whatever their arguments: they choose a value or
# combine truth values.
_VALUE_CHOOSING_CALLS = (
    sqlglot_exp.Case, sqlglot_exp.If, sqlglot_exp.Coalesce, sqlglot_exp.Exists, sqlglot_exp.And, sqlglot_exp.Or,
    sqlglot_exp.Xor,
)


def copies_timestamps_only(sql: str, schemas: Mapping[str, Any]) -> bool:
    """Whether ``sql`` (MySQL dialect) can be maintained in UTC and give the same rows as in the zone of any reader,
    one with a DST fold included. Its TIMESTAMPs are only copied, tested for NULL or read as UNIX_TIMESTAMP, no
    clause compares rows (in a fold two instants share a wall time and compare equal), and nothing else in it
    reads the session's zone (``_reads_the_zone``). It is an allow-list: what it does not know is rejected, and
    a view it rejects is maintained in the writer's zone, which is exact for a reader of that zone. A VIRTUAL generated
    column is evaluated where it is read, so a view that may read one is rejected too (``_may_read_virtual_generated_column``)."""
    root = sqlglot.parse_one(sql, read=_sqlglot_dialect(Dialect.MYSQL))
    if root.find(sqlglot_exp.AggFunc, sqlglot_exp.Window) is not None:
        return False
    for query in root.find_all(sqlglot_exp.Select, sqlglot_exp.SetOperation):
        if any(query.args.get(clause) for clause in _ROW_COMPARING_CLAUSES if clause != "distinct"):
            return False
        # UNION ALL is the one set operation that compares no rows.
        union_all = isinstance(query, sqlglot_exp.Union) and not query.args.get("distinct")
        if not union_all and (isinstance(query, sqlglot_exp.SetOperation) or query.args.get("distinct")):
            return False
    for join in root.find_all(sqlglot_exp.Join):
        if join.args.get("using") or str(join.args.get("method") or "").upper() == "NATURAL":
            return False
    if _reads_the_zone(root) or _may_read_virtual_generated_column(root, schemas):
        return False
    resolver = _timestamp_resolver(root, schemas)
    return all(
        not _may_hold_timestamp(column, resolver) or _is_copied(column) for column in root.find_all(sqlglot_exp.Column)
    )


# The nodes of a query that read neither ``div_precision_increment`` nor ``group_concat_max_len``: they copy, compare,
# order, add, subtract or multiply values, or count, sum, take the least or the greatest of them, or are one of the
# string and numeric functions that do not compute a quotient or a concatenation of rows, or only shape the query
# (a window and its frame, a subquery, a set operation, a CTE, a limit): ``walk()`` still visits what such a node
# holds, so a division or a concatenation inside it is found where it is.
_SETTING_BLIND_NODES = frozenset(
    {
        sqlglot_exp.Select, sqlglot_exp.From, sqlglot_exp.Table, sqlglot_exp.TableAlias, sqlglot_exp.Identifier,
        sqlglot_exp.Alias, sqlglot_exp.Paren, sqlglot_exp.Column, sqlglot_exp.Star, sqlglot_exp.Literal,
        sqlglot_exp.Boolean, sqlglot_exp.Null, sqlglot_exp.Where, sqlglot_exp.Group, sqlglot_exp.Having,
        sqlglot_exp.Order, sqlglot_exp.Ordered, sqlglot_exp.Join, sqlglot_exp.Distinct, sqlglot_exp.And,
        sqlglot_exp.Or, sqlglot_exp.Not, sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.GT, sqlglot_exp.GTE,
        sqlglot_exp.LT, sqlglot_exp.LTE, sqlglot_exp.Is, sqlglot_exp.In, sqlglot_exp.Between, sqlglot_exp.Add,
        sqlglot_exp.Sub, sqlglot_exp.Mul, sqlglot_exp.Neg, sqlglot_exp.Case, sqlglot_exp.If, sqlglot_exp.Coalesce,
        sqlglot_exp.Sum, sqlglot_exp.Count, sqlglot_exp.Min, sqlglot_exp.Max,
        sqlglot_exp.Like, sqlglot_exp.Upper, sqlglot_exp.Lower, sqlglot_exp.Length, sqlglot_exp.Substring,
        sqlglot_exp.Concat, sqlglot_exp.Trim, sqlglot_exp.Abs, sqlglot_exp.Round, sqlglot_exp.Floor,
        sqlglot_exp.Ceil, sqlglot_exp.Cast, sqlglot_exp.DataType, sqlglot_exp.DataTypeParam,
        sqlglot_exp.Window, sqlglot_exp.WindowSpec, sqlglot_exp.Subquery, sqlglot_exp.Union,
        sqlglot_exp.Except, sqlglot_exp.Intersect, sqlglot_exp.With, sqlglot_exp.CTE, sqlglot_exp.Limit,
        sqlglot_exp.Offset,
    }
)
_PINNABLE_SETTINGS = ("div_precision_increment", "group_concat_max_len")
# The nodes that read exactly one of them.
_SETTING_READING_NODES = {
    sqlglot_exp.Div: "div_precision_increment",
    sqlglot_exp.Avg: "div_precision_increment",
    sqlglot_exp.GroupConcat: "group_concat_max_len",
}
# VAR_*, STDDEV_*, STD and VARIANCE, as sqlglot names them. MySQL (8.4, 9.7) computes them in DOUBLE whatever the
# argument: they read no setting. MariaDB (10.11, 11.8) computes them over an INT or DECIMAL argument as a DECIMAL
# whose scale follows ``div_precision_increment`` (the value and the type of the result), and over a DOUBLE one in
# DOUBLE, which reads none. ``group_concat_max_len`` never matters to them.
_STATISTICAL_AGGREGATES = (
    sqlglot_exp.Variance, sqlglot_exp.VariancePop, sqlglot_exp.Stddev, sqlglot_exp.StddevPop, sqlglot_exp.StddevSamp,
)
# The aggregates that concatenate rows into one value (a result longer than ``group_concat_max_len`` is an error
# in a strict INSERT or UPDATE): sqlglot knows GROUP_CONCAT; the JSON ones are calls, told by their name.
_CONCATENATING_CALLS = ("JSON_ARRAYAGG", "JSON_OBJECTAGG")


def _is_concatenation(node: sqlglot_exp.Expr) -> bool:
    if isinstance(node, sqlglot_exp.GroupConcat):
        return True
    if isinstance(node, sqlglot_exp.JSONObjectAgg):
        return True
    return isinstance(node, sqlglot_exp.Anonymous) and str(node.name).upper() in _CONCATENATING_CALLS


def view_concatenates_rows(sql: str) -> bool:
    """Whether ``sql`` (MySQL dialect) has a GROUP_CONCAT, JSON_ARRAYAGG or JSON_OBJECTAGG (see
    ``_is_concatenation``): the aggregates whose result ``group_concat_max_len`` can cut."""
    root = sqlglot.parse_one(sql, read=_sqlglot_dialect(Dialect.MYSQL))
    return any(_is_concatenation(node) for node in root.walk())


def _statistical_aggregate_reads_a_setting(
    node: sqlglot_exp.Expr, resolver: ScopeResolver, *, mariadb: bool
) -> bool:
    """Whether a VAR_*/STDDEV_* call reads ``div_precision_increment``: on MariaDB unless its argument is a column
    that resolves to a declared DOUBLE or FLOAT (any other argument, an expression included, is not provable)."""
    if not mariadb:
        return False
    argument = node.this
    if not isinstance(argument, sqlglot_exp.Column):
        return True
    found = resolver.resolve(argument)
    return not (
        found.ok
        and found.column is not None
        and numeric_type_family(norm_type(found.column.data_type), _sqlglot_dialect(Dialect.MYSQL)) == "float"
    )


def session_settings_a_view_may_read(sql: str, schemas: Mapping[str, Any], *, mariadb: bool) -> FrozenSet[str]:
    """Which of ``div_precision_increment`` (a quotient, ``AVG``, on MariaDB ``VAR_*`` and ``STDDEV_*`` of an exact
    argument) and ``group_concat_max_len`` (``GROUP_CONCAT``) the result of ``sql`` (MySQL dialect) may follow on
    this engine. It is an allow-list: only the nodes of ``_SETTING_BLIND_NODES`` read neither, and only
    ``_SETTING_READING_NODES`` and the statistical aggregates read just one; what it does not know (a call) may read
    both, and so may a VIRTUAL generated column (evaluated where it is read). A view that reads neither needs no pin
    in its triggers."""
    root = sqlglot.parse_one(sql, read=_sqlglot_dialect(Dialect.MYSQL))
    reads: Set[str] = set()
    unknown = _may_read_virtual_generated_column(root, schemas)
    resolver = ScopeResolver(root, {name.lower(): table for name, table in schemas.items()})
    for node in root.walk():
        if type(node) in _SETTING_BLIND_NODES:
            continue
        if isinstance(node, _STATISTICAL_AGGREGATES):
            if _statistical_aggregate_reads_a_setting(node, resolver, mariadb=mariadb):
                reads.add("div_precision_increment")
            continue
        named = _SETTING_READING_NODES.get(type(node))
        if _is_concatenation(node):
            named = "group_concat_max_len"
        if named is None:
            unknown = True
        else:
            reads.add(named)
    return frozenset(_PINNABLE_SETTINGS) if unknown else frozenset(reads)


def _may_read_virtual_generated_column(root: sqlglot_exp.Expr, schemas: Mapping[str, Any]) -> bool:
    """Whether ``root`` may read a VIRTUAL generated column of a table it names (by name or through a ``*``). The
    server evaluates it where it is read, in the reader's session zone, so a trigger pinned to UTC would compute
    ``CAST(ts AS CHAR)`` or ``HOUR(ts)`` in UTC while the live view computes it in the session zone. A STORED one
    is a base value like any other. The match is by name, so it over-approximates."""
    tables = {name.lower(): table for name, table in schemas.items()}
    virtual = {
        column.name.lower()
        for table in root.find_all(sqlglot_exp.Table)
        if (named := tables.get(table.name.lower())) is not None
        for column in named.columns.values()
        if column.generated and column.generated_virtual
    }
    if not virtual:
        return False
    if root.find(sqlglot_exp.Star) is not None:
        return True
    return any(column.name.lower() in virtual for column in root.find_all(sqlglot_exp.Column))


def _may_hold_timestamp(column: sqlglot_exp.Column, resolver: ScopeResolver) -> bool:
    """Whether ``column`` is, or may be, a TIMESTAMP: resolved by its source, not by its name."""
    found = resolver.resolve(column)
    if found.ok and found.column is not None:
        return is_timestamp(found.column)
    if found.expr is not None:
        leaves = resolver.leaf_columns(found.expr)
        return leaves is None or any(is_timestamp(leaf) for leaf in leaves)
    return True  # a ``*`` or a source the resolver cannot follow


def _names_a_utc_offset(text: str) -> bool:
    """``'2024-07-01 10:00:00+00:00'``: MySQL converts a literal with an offset to the session's zone."""
    try:
        return datetime.fromisoformat(text).tzinfo is not None
    except ValueError:
        return False


def _reads_the_zone(root: sqlglot_exp.Expr) -> bool:
    """Whether anything but the TIMESTAMP copies of ``root`` may read the session's time zone: a literal with an
    offset, or a call other than those that choose a value, UNIX_TIMESTAMP of a column, MICROSECOND and a cast of a
    literal."""
    if any(literal.is_string and _names_a_utc_offset(literal.this) for literal in root.find_all(sqlglot_exp.Literal)):
        return True
    return any(not _is_zone_blind_call(call) for call in root.find_all(sqlglot_exp.Func))


def _is_zone_blind_call(call: sqlglot_exp.Func) -> bool:
    if isinstance(call, _VALUE_CHOOSING_CALLS):
        return True
    if isinstance(call, sqlglot_exp.Anonymous):
        name = str(call.name).upper()
        return name == "MICROSECOND" or (
            name == "UNIX_TIMESTAMP" and len(call.expressions) == 1 and isinstance(call.expressions[0], sqlglot_exp.Column)
        )
    if isinstance(call, sqlglot_exp.Extract):
        return str(call.this).upper() == "MICROSECOND"
    return isinstance(call, sqlglot_exp.Cast) and isinstance(call.this, sqlglot_exp.Literal) and call.this.is_string


def _is_copied(node: sqlglot_exp.Expr) -> bool:
    """Whether the TIMESTAMP in ``node`` reaches the result, or a test that no zone changes, as it is. Only for a
    view that passed ``_reads_the_zone``."""
    while True:
        parent = node.parent
        if isinstance(parent, _COPYING_NODES):
            node = parent
        elif isinstance(parent, sqlglot_exp.Case) and node.arg_key == "default":
            node = parent
        elif isinstance(parent, sqlglot_exp.If) and node.arg_key in ("true", "false"):
            case = parent.parent
            node = case if parent.arg_key == "ifs" and isinstance(case, sqlglot_exp.Case) else parent
        elif isinstance(parent, sqlglot_exp.Is):
            return isinstance(parent.expression, sqlglot_exp.Null)
        elif isinstance(parent, (sqlglot_exp.Anonymous, sqlglot_exp.Extract)):
            return True  # UNIX_TIMESTAMP or MICROSECOND: ``_reads_the_zone`` has admitted no other call
        elif isinstance(parent, sqlglot_exp.Select) and node.arg_key == "expressions":
            query: sqlglot_exp.Expr = parent
            while isinstance(query.parent, sqlglot_exp.SetOperation):
                query = query.parent
            outer = query.parent
            if outer is None or isinstance(outer, sqlglot_exp.CTE):
                return True
            if not isinstance(outer, sqlglot_exp.Subquery):
                return False
            if isinstance(outer.parent, (sqlglot_exp.From, sqlglot_exp.Join)):
                return True  # a derived table: where its column is used is judged there
            node = outer  # a scalar subquery is the value it selects
        else:
            return False


# --- SQLite date and time functions -----------------------------------------


class _SQLiteRawCalls(_SQLiteDialect):
    """SQLite whose date, time, random and change-count calls stay unmodelled
    (``Anonymous``), so every argument is kept in the order written."""

    class Parser(_SQLiteDialect.Parser):
        FUNCTIONS = {
            k: v for k, v in _SQLiteDialect.Parser.FUNCTIONS.items()
            if k not in {"DATE", "TIME", "DATETIME", "JULIANDAY", "UNIXEPOCH", "STRFTIME", "TIMEDIFF", "RANDOM"}
        }


# function -> (positions of its time values, first position of its modifiers)
_SQLITE_TIME_FUNCTIONS: Dict[str, Tuple[Tuple[int, ...], int]] = {
    "DATE": ((0,), 1), "TIME": ((0,), 1), "DATETIME": ((0,), 1), "JULIANDAY": ((0,), 1), "UNIXEPOCH": ((0,), 1),
    "STRFTIME": ((1,), 2), "TIMEDIFF": ((0, 1), 2),
}
# A time value that names the clock; modifiers that read the process time zone.
_SQLITE_CLOCK_VALUES = frozenset({"now", "subsec", "subsecond"})
_SQLITE_ZONE_MODIFIERS = frozenset({"localtime", "utc"})
# Built-ins that return a number (or NULL), whatever their arguments.
_SQLITE_NUMERIC_FUNCTIONS = frozenset({
    "ABS", "ROUND", "LENGTH", "OCTET_LENGTH", "INSTR", "UNIXEPOCH", "JULIANDAY", "SIGN", "CEIL", "CEILING", "FLOOR",
    "COUNT", "SUM", "TOTAL", "AVG", "RANDOM", "CHANGES", "TOTAL_CHANGES", "LAST_INSERT_ROWID", "UNICODE", "LIKELIHOOD",
    "MOD", "POW", "POWER", "SQRT", "LN", "LOG", "LOG2", "LOG10", "EXP", "SIN", "COS", "TAN", "ATAN", "ATAN2", "PI",
    "DEGREES", "RADIANS", "TRUNC", "JSON_VALID", "JSON_ARRAY_LENGTH", "ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE",
})
# Pure built-ins the value of a constant expression may call (evaluated by SQLite itself).
_SQLITE_PURE_FUNCTIONS = frozenset({
    "LOWER", "UPPER", "SUBSTR", "SUBSTRING", "REPLACE", "TRIM", "LTRIM", "RTRIM", "CHAR", "COALESCE", "IFNULL",
    "NULLIF", "PRINTF", "FORMAT", "HEX", "UNHEX", "QUOTE", "TYPEOF", "LENGTH", "CONCAT", "CONCAT_WS", "IIF", "ABS",
    "DATE", "TIME", "DATETIME", "STRFTIME", "JULIANDAY", "UNIXEPOCH", "MIN", "MAX",
})
_SQLITE_PASS_THROUGH = frozenset({"COALESCE", "IFNULL", "MIN", "MAX", "NULLIF", "LOWER", "UPPER", "TRIM", "LTRIM", "RTRIM", "SUBSTR", "SUBSTRING", "REPLACE", "IIF", "PRINTF", "FORMAT", "CONCAT", "CONCAT_WS", "HEX", "UNHEX", "QUOTE", "CHAR"})
# The STRICT column types a stored value cannot be text in (a REAL column is introspected as DOUBLE).
_SQLITE_NUMERIC_STORAGE = frozenset({"INT", "INTEGER", "REAL", "DOUBLE"})


# Nodes whose value is a number or NULL, whatever their operands (arithmetic, comparisons, logic).
_NUMBER_NODES = (
    sqlglot_exp.Null, sqlglot_exp.Boolean, sqlglot_exp.Neg, sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul,
    sqlglot_exp.Div, sqlglot_exp.Mod, sqlglot_exp.IntDiv, sqlglot_exp.BitwiseAnd, sqlglot_exp.BitwiseOr,
    sqlglot_exp.BitwiseXor, sqlglot_exp.BitwiseLeftShift, sqlglot_exp.BitwiseRightShift, sqlglot_exp.BitwiseNot,
    sqlglot_exp.Not, sqlglot_exp.Connector, sqlglot_exp.Predicate,
)


class _Verdict(enum.IntEnum):
    """Whether an expression can be a keyword: never, in the data only, or always."""

    NEVER = 0
    DATA = 1
    ALWAYS = 2


@dataclass
class _Source:
    """What a column of the query reads: a base table, or the expressions of a derived table."""

    table: Optional[Any] = None  # TableSchema
    scope: Optional[Scope] = None
    column: str = ""


class _SqliteClockAnalysis:
    def __init__(self, root: sqlglot_exp.Expr, schemas: Mapping[str, Any]) -> None:
        self.root = root
        self.schemas = schemas
        self.scope_of: Dict[int, Scope] = {}
        try:
            top = build_scope(root)
        except sqlglot.errors.SqlglotError:
            top = None
        for scope in (top.traverse() if top is not None else ()):
            for col in scope.columns:
                self.scope_of[id(col)] = scope
        self._depth = 0

    def first_use(self) -> Optional[NondeterministicUse]:
        found: Optional[NondeterministicUse] = None
        for node in self.root.walk():
            if not isinstance(node, sqlglot_exp.Anonymous):
                continue
            name = str(node.name).upper()
            positions = _SQLITE_TIME_FUNCTIONS.get(name)
            if positions is None:
                continue
            verdict = self._call_verdict(name, node, positions)
            if verdict is _Verdict.ALWAYS:
                return _use(node, name, Kind.CLOCK, Dialect.SQLITE)
            if verdict is _Verdict.DATA and found is None:
                found = _use(node, name, Kind.DATA_DEPENDENT_CLOCK, Dialect.SQLITE)
        return found

    def _call_verdict(self, name: str, node: sqlglot_exp.Anonymous, spec: Tuple[Tuple[int, ...], int]) -> _Verdict:
        values, first_modifier = spec
        args = list(node.expressions)
        if len(args) <= values[0]:  # no time value: the clock (strftime('%s') too)
            return _Verdict.ALWAYS
        verdict = _Verdict.NEVER
        for i in values:
            if i < len(args):
                verdict = max(verdict, self.may_equal(args[i], _SQLITE_CLOCK_VALUES))
        for arg in args[first_modifier:]:
            verdict = max(verdict, self.may_equal(arg, _SQLITE_ZONE_MODIFIERS))
        return verdict

    # -- may an expression's value be one of ``words``? --------------------------------

    def may_equal(self, expr: sqlglot_exp.Expr, words: FrozenSet[str]) -> _Verdict:
        if self._depth > 24:
            return _Verdict.DATA
        self._depth += 1
        try:
            return self._may_equal(expr, words)
        finally:
            self._depth -= 1

    def _may_equal(self, expr: sqlglot_exp.Expr, words: FrozenSet[str]) -> _Verdict:
        while isinstance(expr, (sqlglot_exp.Paren, sqlglot_exp.Pos, sqlglot_exp.Collate)):
            expr = expr.this
        if isinstance(expr, _NUMBER_NODES):
            return _Verdict.NEVER
        folded = self._fold(expr)
        if folded is not _UNKNOWN:
            return _Verdict.ALWAYS if _text_in(folded, words) else _Verdict.NEVER
        if isinstance(expr, sqlglot_exp.Cast):
            return self._cast(expr, words)
        if isinstance(expr, sqlglot_exp.DPipe):
            return self._concatenation(expr, words)
        if isinstance(expr, sqlglot_exp.Case):
            branches = [i.args["true"] for i in expr.args.get("ifs") or () if not _holds_a_number(i)]
            if expr.args.get("default") is not None:
                branches.append(expr.args["default"])
            return max((self.may_equal(b, words) for b in branches), default=_Verdict.NEVER)
        if isinstance(expr, sqlglot_exp.Column):
            return self._column(expr, words)
        if isinstance(expr, sqlglot_exp.Subquery):
            return self._projection(expr.this, 0, words)
        if isinstance(expr, (sqlglot_exp.Coalesce, sqlglot_exp.Anonymous, sqlglot_exp.Func)):
            return self._call(expr, words)
        return _Verdict.DATA

    def _cast(self, expr: sqlglot_exp.Cast, words: FrozenSet[str]) -> _Verdict:
        target = expr.args.get("to")
        text = target.sql(dialect="sqlite").upper() if target is not None else ""
        # SQLite gives a type name its affinity by substring: INT, then CHAR/CLOB/TEXT, then BLOB, then REAL/FLOA/DOUB.
        if "INT" in text:
            return _Verdict.NEVER
        if not any(w in text for w in ("CHAR", "CLOB", "TEXT", "BLOB")) and any(
            w in text for w in ("REAL", "FLOA", "DOUB", "NUM", "DEC", "BOOL")
        ):
            return _Verdict.NEVER
        return self.may_equal(expr.this, words)

    def _concatenation(self, expr: sqlglot_exp.DPipe, words: FrozenSet[str]) -> _Verdict:
        operands: List[sqlglot_exp.Expr] = []
        stack = [expr]
        while stack:
            node = stack.pop()
            if isinstance(node, sqlglot_exp.DPipe):
                stack += [node.expression, node.this]
            else:
                operands.append(node)
        # The result contains every constant operand: one no keyword contains cannot yield a keyword.
        for operand in operands:
            folded = self._fold(operand)
            if folded is not _UNKNOWN and isinstance(folded, (str, int, float)):
                piece = str(folded).lower()
                if not any(piece in w for w in words):
                    return _Verdict.NEVER
        return _Verdict.DATA

    def _call(self, expr: sqlglot_exp.Expr, words: FrozenSet[str]) -> _Verdict:
        name = str(expr.name).upper() if isinstance(expr, sqlglot_exp.Anonymous) else (expr.sql_name().upper() if isinstance(expr, sqlglot_exp.Func) else "")
        args = list(expr.args.get("expressions") or ()) + ([expr.this] if expr.this is not None else [])
        if name in _SQLITE_NUMERIC_FUNCTIONS or isinstance(
            expr, (sqlglot_exp.Abs, sqlglot_exp.Length, sqlglot_exp.Round, sqlglot_exp.Floor, sqlglot_exp.Ceil)
        ):
            return _Verdict.NEVER
        if name in ("DATE", "TIME", "DATETIME", "TIMEDIFF"):
            return _Verdict.NEVER  # ISO text, a duration or NULL
        if name == "STRFTIME" or isinstance(expr, sqlglot_exp.TimeToStr):
            # The format is the text of the result: a format with no directive that spells a keyword.
            fmt = expr.args.get("format") or (args[0] if args else None)
            return self.may_equal(fmt, words) if fmt is not None else _Verdict.DATA
        if name in _SQLITE_PASS_THROUGH or isinstance(expr, sqlglot_exp.Coalesce):
            # A value it returns is one of its arguments (or a transformation of one); a keyword can come out
            # of text functions, so each argument counts.
            return max((self.may_equal(a, words) for a in args), default=_Verdict.NEVER)
        return _Verdict.DATA

    def _column(self, col: sqlglot_exp.Column, words: FrozenSet[str]) -> _Verdict:
        sources = self._sources(col)
        quoted = not col.table and isinstance(col.this, sqlglot_exp.Identifier) and col.this.args.get("quoted")
        if quoted and str(col.name).lower() in words:
            if not sources:  # a double-quoted word that names no column is the string
                return _Verdict.ALWAYS
        if not sources:
            return _Verdict.DATA
        return max(self._source_verdict(s, words) for s in sources)

    def _sources(self, col: sqlglot_exp.Column) -> List[_Source]:
        scope = self.scope_of.get(id(col))
        if scope is None:
            return []
        name = str(col.name).lower()
        out: List[_Source] = []
        for alias, source in scope.sources.items():
            if col.table and alias.lower() != col.table.lower():
                continue
            if isinstance(source, sqlglot_exp.Table):
                ts = self.schemas.get(source.name.lower()) if not source.args.get("db") else None
                if ts is None:
                    out.append(_Source())  # unknown table (a view, a table function): unprovable
                elif name in {c.lower() for c in ts.columns}:
                    out.append(_Source(table=ts, column=name))
                elif col.table:
                    out.append(_Source())
            elif isinstance(source, Scope):
                out.append(_Source(scope=source, column=name))
            else:
                out.append(_Source())
        return out

    def _source_verdict(self, source: _Source, words: FrozenSet[str]) -> _Verdict:
        if source.table is not None:
            col = {c.lower(): d for c, d in source.table.columns.items()}[source.column]
            if source.table.strict and not col.generated and norm_type(col.data_type) in _SQLITE_NUMERIC_STORAGE:
                return _Verdict.NEVER
            return _Verdict.DATA
        if source.scope is None:
            return _Verdict.DATA
        return self._projection_of(source.scope.expression, source.column, words)

    def _projection_of(self, query: sqlglot_exp.Expr, column: str, words: FrozenSet[str]) -> _Verdict:
        """Verdict over the values of output column ``column`` of a derived table or CTE."""
        position = self._position(query, column)
        if position is None:
            return _Verdict.DATA
        return self._projection(query, position, words)

    def _position(self, query: sqlglot_exp.Expr, column: str) -> Optional[int]:
        parent = query.parent
        if isinstance(query, sqlglot_exp.Subquery):
            query = query.this
        alias = query.args.get("alias") if isinstance(query, sqlglot_exp.Values) else None
        if alias is None and parent is not None:
            alias = parent.args.get("alias") if isinstance(parent, (sqlglot_exp.CTE, sqlglot_exp.Subquery, sqlglot_exp.Table)) else None
        listed = [str(c.name).lower() for c in alias.columns] if alias is not None and alias.columns else []
        if listed:
            return listed.index(column) if column in listed else None
        if isinstance(query, sqlglot_exp.Values):
            return int(column[6:]) - 1 if column.startswith("column") and column[6:].isdigit() else None
        first = query
        while isinstance(first, sqlglot_exp.SetOperation):
            first = first.this
        if isinstance(first, sqlglot_exp.Subquery):
            first = first.this
        if not isinstance(first, sqlglot_exp.Select):
            return None
        names = [str(e.alias_or_name).lower() for e in first.expressions]
        if any(isinstance(e, sqlglot_exp.Star) or (isinstance(e, sqlglot_exp.Column) and isinstance(e.this, sqlglot_exp.Star)) for e in first.expressions):
            return None
        return names.index(column) if column in names else None

    def _projection(self, query: sqlglot_exp.Expr, position: int, words: FrozenSet[str]) -> _Verdict:
        if isinstance(query, sqlglot_exp.Subquery):
            query = query.this
        if isinstance(query, sqlglot_exp.Values):
            rows = [t.expressions for t in query.expressions if isinstance(t, sqlglot_exp.Tuple)]
            if any(len(r) <= position for r in rows) or len(rows) != len(query.expressions):
                return _Verdict.DATA
            return max((self.may_equal(r[position], words) for r in rows), default=_Verdict.NEVER)
        if isinstance(query, sqlglot_exp.SetOperation):
            return max(self._projection(query.this, position, words), self._projection(query.expression, position, words))
        if isinstance(query, sqlglot_exp.Select):
            items = query.expressions
            if len(items) <= position or any(isinstance(e, sqlglot_exp.Star) or (isinstance(e, sqlglot_exp.Column) and isinstance(e.this, sqlglot_exp.Star)) for e in items):
                return _Verdict.DATA
            item = items[position]
            return self.may_equal(item.this if isinstance(item, sqlglot_exp.Alias) else item, words)
        return _Verdict.DATA

    # -- constant folding --------------------------------------------------------------

    def _fold(self, expr: sqlglot_exp.Expr) -> Any:
        """The value SQLite gives a constant expression (str, int, float, bytes or None), or ``_UNKNOWN``."""
        for node in expr.walk():
            if isinstance(node, (sqlglot_exp.Column, sqlglot_exp.Subquery, sqlglot_exp.Select, sqlglot_exp.Placeholder, sqlglot_exp.Parameter)):
                return _UNKNOWN
            if isinstance(node, sqlglot_exp.Anonymous) and str(node.name).upper() not in _SQLITE_PURE_FUNCTIONS:
                return _UNKNOWN
            if isinstance(node, sqlglot_exp.Func) and not isinstance(node, sqlglot_exp.Anonymous) and _call_names(node) & (
                _CLOCK_KEYWORDS | {"RAND", "UUID", "CURRENTTIMESTAMP", "CURRENTDATE", "CURRENTTIME"}
            ):
                return _UNKNOWN
        try:
            sql = "SELECT " + expr.sql(dialect="sqlite")
            conn = sqlite3.connect(":memory:")
            try:
                return conn.execute(sql).fetchone()[0]
            finally:
                conn.close()
        except (sqlite3.Error, ValueError, sqlglot.errors.SqlglotError):
            return _UNKNOWN


_UNKNOWN = object()


def _holds_a_number(branch: sqlglot_exp.If) -> bool:
    """``WHEN typeof(X) IN ('integer', 'real') THEN X`` (or ``= 'real'``): SQLite stores a keyword as text."""
    condition, value = branch.this, branch.args["true"]
    if isinstance(condition, sqlglot_exp.In):
        subject, tests = condition.this, list(condition.expressions)
    elif isinstance(condition, sqlglot_exp.EQ):
        subject, tests = condition.this, [condition.expression]
    else:
        return False
    return (
        isinstance(subject, sqlglot_exp.Typeof)
        and subject.this == value
        and bool(tests)
        and all(isinstance(t, sqlglot_exp.Literal) and t.is_string and t.name.lower() in ("integer", "real") for t in tests)
    )


def _text_in(value: Any, words: Iterable[str]) -> bool:
    """Whether SQLite reads ``value`` as one of ``words``: a text value or a blob read as text compares up to
    its first NUL, without regard to case."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    return isinstance(value, str) and value.split("\0", 1)[0].lower() in words
