"""Affinity of the columns of a SQLite view, and when a table column can store them unchanged.

SQLite gives every column of a view an affinity (the affinity of the column or CAST it is, or none for any other
expression) and a comparison converts its operands by the affinity of the *columns* in it. A stored copy of a view
column must therefore have the affinity of the view's column; and a table column converts every value written to it
to its own affinity, so it can have that affinity only when the view returns each value as that affinity makes it.
Three cases are not:

* a compound SELECT whose arms disagree on the affinity of a column (SQLite reports BLOB or the affinity of the first
  arm, while the other arms return their own values: ``SELECT int_col UNION ALL SELECT real_col`` returns 5.0 under
  INTEGER affinity, which a table column would store as 5). A filter on the view is also pushed down into each arm,
  which compares by the affinity of the arm's own column (``WHERE a = '0'`` is true of the integer 0 of one arm and
  false of the literal 0 of another), so the live view itself answers by how SQLite plans the read;
* a ``CAST`` (or a column of a derived table) of ``REAL`` or ``NUMERIC`` affinity: ``CAST(5.0 AS NUMERIC)`` is the
  REAL 5.0 which a NUMERIC column stores as the integer 5, and ``CAST('-0.0' AS REAL)`` is -0.0 which a REAL column
  stores as 0.0.

Such views are refused (``compound_problems``, ``unstorable_columns``) with a remedy.
"""

from __future__ import annotations

from typing import Callable, List, Optional, Sequence, Set

import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from .engines import Dialect
from .sql_frontend import _sqlite_type_affinity, parse_sql_ast

#: Reads the columns of a SELECT: the declared type SQLite reports for each, or why it cannot be read.
ArmColumns = Callable[[str], "Sequence[str] | str"]


def sqlite_result_affinity(declared: str) -> str:
    """The affinity class of a view column from the declared type SQLite reports for it: ``NONE`` for an expression
    (it reports no type), else the affinity of that type, which includes ``BLOB`` (a column declared BLOB, ANY or
    with no type). The two differ in a comparison: a column compared with an expression takes the affinity of the
    column (``NONE`` expression vs TEXT column: the text conversion applies), while two columns compare without
    conversion unless one is numeric (``BLOB`` column vs TEXT column)."""
    return _sqlite_type_affinity(declared) if declared.strip() else "NONE"


def _arms(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    """The SELECTs of a compound select, left to right, through parentheses and nested set operations."""
    while isinstance(node, sqlglot_exp.Subquery) and not node.args.get("alias"):
        node = node.this
    if isinstance(node, sqlglot_exp.SetOperation):
        return _arms(node.this) + _arms(node.expression)
    return [node]


def _is_star(item: sqlglot_exp.Expr) -> bool:
    return isinstance(item, sqlglot_exp.Star) or (isinstance(item, sqlglot_exp.Column) and isinstance(item.this, sqlglot_exp.Star))


def _peeled(item: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
    """The expression of an output item without its alias, parentheses and collation (none of which changes the value
    or its affinity)."""
    node = item.this if isinstance(item, sqlglot_exp.Alias) else item
    while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Collate)):
        node = node.this
    return node


def _exposed_names(select: sqlglot_exp.Select, names: Set[str]) -> Optional[Set[str]]:
    """The names under which ``select`` outputs a column of its source named in ``names`` and nothing else (``c``,
    ``s.c``, with a collation or an alias; ``*`` keeps every name): any expression around it gives the value no
    affinity, so no comparison sees the affinity of the source column. ``None`` when there is no such item."""
    out: Set[str] = set()
    for item in select.expressions:
        node = _peeled(item)
        if _is_star(node):
            return set(names)
        if isinstance(node, sqlglot_exp.Column) and node.name.lower() in names:
            out.add(item.alias_or_name.lower())
    return out or None


def _reaches_output(node: sqlglot_exp.Expr, name: Optional[str], seen: Optional[Set[str]] = None) -> bool:
    """Whether the column ``name`` of the set operation (or the derived table) ``node`` (``None``: unknown) can reach
    an output column with its affinity: false inside a predicate (``IN (...)``, ``EXISTS (...)``, WHERE, HAVING, an ON
    condition), where only comparisons see its values, for a derived table whose column is output only inside an
    expression, and for a CTE every reference of which is one of these."""
    names = None if name is None else {name}
    child, cur = node, node.parent
    pending = isinstance(node, sqlglot_exp.Table)
    seen = seen if seen is not None else set()
    while cur is not None:
        if isinstance(cur, (sqlglot_exp.Where, sqlglot_exp.Having, sqlglot_exp.In, sqlglot_exp.Exists)):
            return False
        if isinstance(cur, sqlglot_exp.Join) and cur.args.get("on") is child:
            return False
        if isinstance(cur, sqlglot_exp.CTE):
            cte = cur.alias.lower()
            if cte in seen:
                return True
            root = cur.root()
            uses = [t for t in root.find_all(sqlglot_exp.Table) if t.name.lower() == cte and not t.db and t.parent is not cur]
            # a name this walk cannot trace through (a column renamed on the way) is followed by whatever it is called
            return any(_reaches_output(t, None if names is None else next(iter(names)), seen | {cte}) for t in uses)
        if isinstance(cur, sqlglot_exp.Subquery) and cur.alias and isinstance(cur.parent, (sqlglot_exp.From, sqlglot_exp.Join)):
            pending = True
        elif isinstance(cur, sqlglot_exp.Select) and pending:
            pending = False
            if names is not None:
                names = _exposed_names(cur, names)
                if names is None:
                    return False
        child, cur = cur, cur.parent
    return True


_CONVERTING = frozenset({"REAL", "NUMERIC"})


def _is_base_table(source: sqlglot_exp.Expr, ctes: Set[str]) -> bool:
    return isinstance(source, sqlglot_exp.Table) and isinstance(source.this, sqlglot_exp.Identifier) and source.name.lower() not in ctes


def _sources(arm: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    found = [src for src in [arm.args.get("from_"), *(arm.args.get("joins") or [])] if src is not None]
    return [src.this for src in found]


def _all_base_sources(arm: sqlglot_exp.Expr, ctes: Set[str]) -> bool:
    return all(_is_base_table(src, ctes) for src in _sources(arm))


def _is_base_column(arm: sqlglot_exp.Expr, item: sqlglot_exp.Expr, ctes: Set[str]) -> bool:
    """Whether the output ``item`` of ``arm`` is a column of a base table: the value a table column of the same
    affinity holds, which that affinity has converted already (a second conversion changes nothing)."""
    node = _peeled(item)
    if not isinstance(node, sqlglot_exp.Column) or isinstance(node.this, sqlglot_exp.Star):
        return False
    sources = _sources(arm)
    if node.table:
        match = [src for src in sources if src.alias_or_name.lower() == node.table.lower()]
        return len(match) == 1 and _is_base_table(match[0], ctes)
    return all(_is_base_table(src, ctes) for src in sources)


#: The affinities of the argument of a ``CAST`` to ``REAL`` / ``NUMERIC`` whose result a column of the target affinity
#: stores unchanged: a base column holds, for these, only values the cast returns as they are (an INTEGER or REAL
#: column no ``-0.0`` and, for REAL, no integral float; the cast of a TEXT column to NUMERIC is already numeric).
_CAST_STORES_AS_IS = {"REAL": frozenset({"INTEGER", "REAL"}), "NUMERIC": frozenset({"INTEGER", "TEXT", "NUMERIC"})}


def _is_counting_aggregate(node: sqlglot_exp.Expr, target: str) -> bool:
    """``COUNT`` is an integer; ``SUM``, ``AVG`` and ``TOTAL`` start from ``+0.0`` and so are never ``-0.0``, which is the
    one value a REAL column does not store as it is."""
    if isinstance(node, sqlglot_exp.Count):
        return True
    named = isinstance(node, sqlglot_exp.Anonymous) and str(node.this).upper() == "TOTAL"
    return target == "REAL" and (isinstance(node, (sqlglot_exp.Sum, sqlglot_exp.Avg)) or named)


def _cast_of_base_column(arm: sqlglot_exp.Expr, item: sqlglot_exp.Expr, target: str, ctes: Set[str], arg_columns: ArmColumns, prefix: Optional[sqlglot_exp.Expr]) -> bool:
    node = _peeled(item)
    if not isinstance(node, sqlglot_exp.Cast):
        return False
    if _is_counting_aggregate(node.this, target):
        return True
    if not _is_base_column(arm, node.this, ctes):
        return False
    probe = arm.copy()
    probe.set("expressions", [node.this.copy()])
    for clause in ("where", "group", "having", "order", "limit", "offset", "qualify", "distinct", "windows"):
        probe.set(clause, None)
    read = arg_columns(_with_prefix(probe, prefix))
    return not isinstance(read, str) and len(read) == 1 and sqlite_result_affinity(read[0]) in _CAST_STORES_AS_IS[target]


def unstorable_columns(select_sql: str, declared: Sequence[str], arg_columns: ArmColumns) -> List[str]:
    """Why a column of the view cannot be stored under its affinity although no compound select is involved: one entry
    per output column of ``REAL`` or ``NUMERIC`` affinity that is neither a column of a base table nor the ``CAST`` of
    one that holds nothing the cast changes (``_CAST_STORES_AS_IS``). A table column of these affinities converts what
    is written (an integral ``REAL`` into an integer under ``NUMERIC``, ``-0.0`` into ``0.0`` under ``REAL``), whereas
    ``CAST`` and a column of a derived table return their value unchanged. The other affinities convert only what a
    column of the same affinity has converted before, or what ``CAST`` returns already.

    ``arg_columns(sql)`` reads the declared types of another SELECT, as in ``compound_problems``."""
    classes = [sqlite_result_affinity(d) for d in declared]
    if not any(c in _CONVERTING for c in classes):
        return []
    try:
        root = parse_sql_ast(select_sql, dialect=Dialect.SQLITE)
    except sqlglot.errors.SqlglotError as exc:
        return [f"the definition cannot be parsed ({exc})"]
    prefix = root.args.get("with_")
    ctes = {c.alias.lower() for c in prefix.expressions} if prefix is not None else set()
    out: List[str] = []
    for arm in _arms(root):
        items = _select_items(arm)
        if len(items) != len(classes) or any(_is_star(i) for i in items):
            # a ``*`` expands to columns the text does not list: only base tables' columns are known to be stored as is
            if not all(_is_star(i) or _is_base_column(arm, i, ctes) for i in items) or not _all_base_sources(arm, ctes):
                out.append(f"a column of {arm.sql(dialect='sqlite')} has an affinity that converts values and is not a column of a base table")
            continue
        for j, item in enumerate(items):
            if classes[j] in _CONVERTING and not _is_base_column(arm, item, ctes) and not _cast_of_base_column(arm, item, classes[j], ctes, arg_columns, prefix):
                out.append(f"column {j + 1} has affinity {classes[j]} but is not a column of a base table ({item.sql(dialect='sqlite')})")
    return out


def compound_problems(select_sql: str, declared: Sequence[str], arm_columns: ArmColumns) -> List[str]:
    """Why the view cannot be stored under its columns' affinities: one entry per column of a compound select
    (that can reach the output) whose arms do not all have the same affinity. Empty when every one does, and when no
    output column has an affinity (SQLite gives the compound column none only when no arm has one).

    ``declared`` are the declared types SQLite reports for the output columns of ``select_sql``;
    ``arm_columns(sql)`` the declared types it reports for the columns of another SELECT, or a string saying why it
    cannot (a reference to something that exists only inside the statement). An arm that cannot be read is a
    problem too: nothing is stored under an affinity unless it is proved to keep every value. The ``NULL`` literal
    has no affinity of its own and selects nothing under any comparison, so it agrees with every arm."""
    if all(sqlite_result_affinity(d) == "NONE" for d in declared):
        return []
    try:
        root = parse_sql_ast(select_sql, dialect=Dialect.SQLITE)
    except sqlglot.errors.SqlglotError as exc:
        return [f"the definition cannot be parsed ({exc})"]
    prefix = root.args.get("with_")
    problems: List[str] = []
    for chain in root.find_all(sqlglot_exp.SetOperation):
        if isinstance(chain.parent, sqlglot_exp.SetOperation):
            continue
        arms = _arms(chain)
        columns: List[Sequence[str]] = []
        for arm in arms:
            read = arm_columns(_with_prefix(arm, prefix))
            if isinstance(read, str):
                problems.append(f"{arm.sql(dialect='sqlite')}: {read}")
                break
            columns.append(read)
        else:
            problems.extend(_disagreements(chain, arms, columns))
    return problems


def _with_prefix(node: sqlglot_exp.Expr, prefix: Optional[sqlglot_exp.Expr]) -> str:
    copy = node.copy()
    while isinstance(copy, sqlglot_exp.Subquery) and not copy.args.get("alias"):
        copy = copy.this
    if prefix is not None and copy.args.get("with_") is None and not isinstance(node.parent, sqlglot_exp.CTE):
        copy.set("with_", prefix.copy())
    return copy.sql(dialect="sqlite")


def _select_items(arm: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    while isinstance(arm, sqlglot_exp.Subquery):
        arm = arm.this
    return list(arm.expressions) if isinstance(arm, sqlglot_exp.Select) else []


def _disagreements(chain: sqlglot_exp.Expr, arms: Sequence[sqlglot_exp.Expr], columns: Sequence[Sequence[str]]) -> List[str]:
    width = len(columns[0])
    if any(len(c) != width for c in columns):
        return [f"{arms[0].sql(dialect='sqlite')}: its arms return different numbers of columns"]
    out: List[str] = []
    for j in range(width):
        seen = {}
        for arm, declared in zip(arms, columns):
            items = _select_items(arm)
            item = items[j] if len(items) == width else None
            item = item.this if isinstance(item, sqlglot_exp.Alias) else item
            if isinstance(item, sqlglot_exp.Null):
                continue
            seen.setdefault(sqlite_result_affinity(declared[j]), arm.sql(dialect="sqlite"))
        first = _select_items(arms[0])
        named = first[j] if len(first) == width else None
        # the name of a column a ``*`` expands to is not in the text: unknown, so the column counts as reaching the output
        name = None if named is None or _is_star(named) else named.alias_or_name.lower()
        if len(seen) > 1 and _reaches_output(chain, name):
            out.append(
                f"column {j + 1} has affinity {' in '.join(f'{a} ({sql})' for a, sql in seen.items())}"
            )
    return out
