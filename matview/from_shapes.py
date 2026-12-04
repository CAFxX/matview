"""Shapes of ``FROM`` items, decided on sqlglot's AST.

sqlglot reads a parenthesized join ``(a JOIN b ON ..)`` as an `exp.Subquery`
around the leading member ``a``, which carries the other members as its
``joins``; a function in ``FROM`` as an `exp.Table` whose ``this`` is no
identifier, an `exp.Unnest` or an `exp.Lateral`. Code that stops at an
`exp.Table`, or takes every subquery to hold a query, misses what is inside.
"""

from __future__ import annotations

from typing import AbstractSet, Iterator, Optional

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from .engines import Dialect

__all__ = (
    "function_items",
    "group_members",
    "has_parenthesized_join",
    "is_function_item",
    "is_join_group",
    "pragma_items",
    "reads_from_function",
)

_QUERIES = (sqlglot_exp.Select, sqlglot_exp.SetOperation)


def has_parenthesized_join(root: sqlglot_exp.Expr) -> bool:
    """Whether the output of ``root`` can come from a parenthesized table
    reference or join, at any depth outside conditions."""
    return any(
        (
            node.args.get("joins")  # Only the leading member of a group carries joins.
            or (isinstance(node, sqlglot_exp.Subquery) and isinstance(node.this, sqlglot_exp.Table))
        )
        and not _only_filters(node)
        for node in root.find_all(sqlglot_exp.Subquery, sqlglot_exp.Table)
    )


def is_join_group(item: Optional[sqlglot_exp.Expr]) -> bool:
    """Whether ``item`` (a ``FROM``/``JOIN`` item) is a parenthesized table
    reference or join rather than a derived table."""
    while isinstance(item, sqlglot_exp.Subquery):
        inner = item.this
        if isinstance(inner, sqlglot_exp.Table) or (not isinstance(inner, _QUERIES) and inner.args.get("joins")):
            return True
        item = inner
    return False


def group_members(item: sqlglot_exp.Expr) -> Iterator[sqlglot_exp.Expr]:
    """The items whose names are visible for ``item``, a ``FROM``/``JOIN``
    item: the members of a parenthesized join without an alias, recursively;
    else ``item`` itself."""
    if isinstance(item, sqlglot_exp.Subquery) and item.args.get("alias") is None and is_join_group(item):
        yield from group_members(item.this)
    else:
        yield item
    for join in item.args.get("joins") or ():
        yield from group_members(join.this)


def is_function_item(item: Optional[sqlglot_exp.Expr]) -> bool:
    """Whether ``item`` (a ``FROM``/``JOIN`` item) calls a function."""
    if isinstance(item, sqlglot_exp.Lateral):
        return not isinstance(item.this, sqlglot_exp.Subquery)
    if isinstance(item, sqlglot_exp.Table):
        return not isinstance(item.this, sqlglot_exp.Identifier)
    return isinstance(item, sqlglot_exp.Unnest)


def function_items(root: sqlglot_exp.Expr) -> Iterator[sqlglot_exp.Expr]:
    """Every function called in a table position of ``root``, at any depth."""
    for node in root.walk():
        if isinstance(node, sqlglot_exp.Table):
            if is_function_item(node):
                yield node
        elif isinstance(node, (sqlglot_exp.From, sqlglot_exp.Join, sqlglot_exp.Subquery)):
            item = node.this
            if isinstance(item, (sqlglot_exp.Lateral, sqlglot_exp.Unnest)) and is_function_item(item):
                yield item


def _only_filters(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` sits in a ``WHERE``, ``HAVING`` or join condition, where
    it can decide which rows there are but not what an output column holds."""
    while node.parent is not None:
        if isinstance(node.parent, (sqlglot_exp.Where, sqlglot_exp.Having)):
            return True
        if isinstance(node.parent, sqlglot_exp.Join) and node.arg_key == "on":
            return True
        node = node.parent
    return False


def pragma_items(root: sqlglot_exp.Expr, tables: AbstractSet[str]) -> Iterator[str]:
    """The SQLite pragma table-valued functions ``root`` reads, called or not:
    names starting with ``pragma_`` that are no CTE and none of ``tables``
    (lower-cased)."""
    for node in root.find_all(sqlglot_exp.Table):
        called = isinstance(node.this, sqlglot_exp.Anonymous)
        name = str(node.this.this if called else node.name)
        if not name.lower().startswith("pragma_"):
            continue
        if called or not (name.lower() in tables or _names_a_sqlite_cte(node)):
            yield name


def _names_a_sqlite_cte(table: sqlglot_exp.Table) -> bool:
    """Whether the unqualified ``table`` is a CTE: SQLite resolves a name to any
    member of an enclosing ``WITH`` list."""
    if table.args.get("db") is not None:
        return False
    node = table.parent
    while node is not None:
        with_ = node.args.get("with_", node.args.get("with"))
        if isinstance(with_, sqlglot_exp.With) and table.name.lower() in {c.alias.lower() for c in with_.expressions}:
            return True
        node = node.parent
    return False


def reads_from_function(sql: str, dialect: Dialect) -> bool:
    """Whether the output of the query ``sql`` can come from a function in a
    table position (one that only a condition calls cannot)."""
    try:
        root = sqlglot.parse_one(sql, read=dialect.value)
    except sqlglot.errors.SqlglotError:
        return False  # Refused where the query is parsed.
    return any(not _only_filters(f) for f in function_items(root))
