"""Reads named by engine-canonical view text (sqlglot AST and tokens only).

MySQL and MariaDB report table-level view dependencies at best, never column
reads, but their canonical text qualifies every base-table column
(```db`.`t`.`c``` or ```alias`.`c```) and spells USING/NATURAL joins as ON
conditions. Resolving a qualified reference is then a lookup of the
qualifier in the enclosing scopes, with no name inference. Anything the
lookup cannot place marks the result incomplete instead of guessing.

SQLite's authorizer does not report the columns of USING/NATURAL join
conditions; ``join_column_names`` over-approximates them from the tokens.
``collation_names`` lists the ``COLLATE`` clauses of a text, ``quoted_calls``
the stored-function calls of MariaDB's canonical text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import FrozenSet, List, Optional, Set, Tuple, TypeGuard

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect as SqlglotDialect
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot import TokenType


@dataclass(frozen=True)
class TextReads:
    # (schema, relation) of every relation named in a FROM/JOIN.
    relations: FrozenSet[Tuple[str, str]]
    # (schema, relation, column or None): None marks a relation read whose
    # columns are not named (it still multiplies or filters rows).
    reads: FrozenSet[Tuple[str, str, Optional[str]]]
    complete: bool


def _lookup(scope: Optional[Scope], qualifier: str) -> Optional[object]:
    """The source a qualifier names, in this scope or an enclosing one
    (correlated references). Identifier case is compared case-insensitively:
    the canonical text spells each qualifier as its declaration does."""
    while scope is not None:
        for alias, source in scope.sources.items():
            if alias.lower() == qualifier.lower():
                return source
        scope = scope.parent
    return None


def _is_relation(source: object) -> TypeGuard[exp.Table]:
    """Whether a scope source is a named relation: a table function
    (``JSON_TABLE``, a ``generate_series``) is a ``Table`` whose name is a call,
    and produces rows without reading any relation of its own."""
    return isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)


def _table_key(table: exp.Table, default_schema: str) -> Tuple[str, str]:
    return (table.db or default_schema, table.name)


def qualified_reads(canonical: str, dialect: str, default_schema: str) -> Optional[TextReads]:
    """Relations and column reads of fully qualified canonical text, or None
    when sqlglot cannot parse or scope it."""
    try:
        tree = sqlglot.parse_one(canonical, read=dialect)
        root = build_scope(tree)
    except Exception:  # sqlglot raises ParseError/OptimizeError and others on text it does not model
        return None
    if root is None:
        return None
    relations: Set[Tuple[str, str]] = set()
    reads: Set[Tuple[str, str, Optional[str]]] = set()
    complete = True
    for scope in root.traverse():
        for source in scope.sources.values():
            if isinstance(source, exp.Table) and _is_relation(source):
                relations.add(_table_key(source, default_schema))
        # Output names (a set operation's come from its first branch): an
        # unqualified ORDER BY / HAVING reference to one is not a read.
        expression = scope.expression
        named = expression.named_selects if isinstance(expression, exp.Query) else []
        projections = {name.lower() for name in named}
        for column in scope.columns:
            name = column.name
            qualifier = column.table
            if not qualifier:
                tables = [s for s in scope.sources.values() if _is_relation(s)]
                if name.lower() in projections:
                    continue  # an output alias (ORDER BY / HAVING)
                if len(scope.sources) == 1 and len(tables) == 1:
                    key = _table_key(tables[0], default_schema)
                    reads.add((key[0], key[1], name))
                    continue
                complete = False
                continue
            # MySQL prints a reference through an alias as `db`.`alias`.`c`
            # (a view read as ``m1_w w`` gives `db`.`w`.`c`), so even a
            # three-part name is looked up as an alias first.
            source = _lookup(scope, qualifier)
            if isinstance(source, exp.Table):
                # A table function's own column is no read (its arguments' columns are in scope.columns).
                if _is_relation(source):
                    key = _table_key(source, default_schema)
                    reads.add((key[0], key[1], name))
            elif source is None and column.args.get("db") is not None:
                reads.add((column.db, qualifier, name))
            elif source is None:
                complete = False
            # a Scope source (derived table, CTE) is internal: its own scope
            # reports what it reads from base relations.
    with_columns = {(s, t) for s, t, c in reads if c is not None}
    for relation in relations:
        if relation not in with_columns:
            reads.add((relation[0], relation[1], None))
    return TextReads(relations=frozenset(relations), reads=frozenset(reads), complete=complete)


@dataclass(frozen=True)
class JoinColumns:
    using: FrozenSet[str]  # lower-case column names listed in USING (...)
    natural: bool


def join_column_names(text: str, dialect: str) -> Optional[JoinColumns]:
    """USING column names and whether any NATURAL join occurs, from tokens
    (robust to text sqlglot cannot parse); None if the text cannot be lexed."""
    try:
        tokens = SqlglotDialect.get_or_raise(dialect).tokenize(text)
    except Exception:  # unlexable text: the caller treats every column as read
        return None
    using: Set[str] = set()
    natural = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.token_type == TokenType.NATURAL:
            natural = True
        elif tok.token_type == TokenType.USING and i + 1 < len(tokens) and tokens[i + 1].token_type == TokenType.L_PAREN:
            j = i + 2
            names: List[str] = []
            while j < len(tokens) and tokens[j].token_type != TokenType.R_PAREN:
                if tokens[j].token_type in (TokenType.VAR, TokenType.IDENTIFIER) or tokens[j].text.isidentifier():
                    names.append(tokens[j].text.lower())
                j += 1
            using.update(names)
            i = j
        i += 1
    return JoinColumns(using=frozenset(using), natural=natural)


def collation_names(text: str, dialect: str) -> Optional[Set[str]]:
    """Lower-case names following ``COLLATE``; None if the text cannot be lexed."""
    try:
        tokens = SqlglotDialect.get_or_raise(dialect).tokenize(text)
    except Exception:  # unlexable text: the caller reports the collations as unknown
        return None
    return {name.text.lower() for tok, name in zip(tokens, tokens[1:]) if tok.token_type == TokenType.COLLATE}


def quoted_calls(text: str, dialect: str) -> Optional[Set[Tuple[Optional[str], str]]]:
    """(schema or None, name) of every quoted identifier followed by ``(``:
    MariaDB's canonical text quotes the name of a stored function and no
    built-in one. None if the text cannot be lexed."""
    try:
        tokens = SqlglotDialect.get_or_raise(dialect).tokenize(text)
    except Exception:  # unlexable text: the caller treats the calls as unknown
        return None
    calls: Set[Tuple[Optional[str], str]] = set()
    for i, (name, paren) in enumerate(zip(tokens, tokens[1:])):
        if name.token_type == TokenType.IDENTIFIER and paren.token_type == TokenType.L_PAREN:
            qualified = i >= 2 and tokens[i - 1].token_type == TokenType.DOT
            calls.add((tokens[i - 2].text if qualified else None, name.text))
    return calls


def reads_history(text: str, dialect: str) -> bool:
    """Whether ``text`` reads a table at a point or range of its history
    (MariaDB ``FOR SYSTEM_TIME ...``), from tokens: MariaDB prints
    ``AS OF TIMESTAMP TIMESTAMP'...'``, which sqlglot cannot parse."""
    try:
        tokens = SqlglotDialect.get_or_raise(dialect).tokenize(text)
    except Exception:  # unlexable text: qualified_reads cannot read it either, and reports it incomplete
        return False
    return any(tok.token_type == TokenType.FOR and nxt.text.upper() == "SYSTEM_TIME" for tok, nxt in zip(tokens, tokens[1:]))
