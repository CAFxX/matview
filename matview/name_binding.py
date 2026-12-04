"""How generated maintenance code is quoted and how it names relations.

Generated code runs later, in a writer's session. Neither the view text nor
that session may change what it does:

* every PostgreSQL body is dollar-quoted with a delimiter its text cannot contain
  (`pg_dollar_quote`);
* PostgreSQL functions run with a concrete ``search_path`` ending in ``pg_temp``
  (`pg_pinned_search_path`), and their reads of the tables the view reads are
  schema-qualified where the code is generated: the view's query and the
  fragments derived from it by `qualify_pg_view_sources`, the generator's own
  references by ``_q_source``;
* MySQL and MariaDB resolve a name in a trigger to the writer session's
  ``TEMPORARY`` table, even when it is database-qualified, so every trigger
  first fails the write when a table the view reads, or a matview table, is
  hidden by one (`guard_mysql_temporary_tables`). Reading through views
  instead, which would maintain such writes, changes plans: MySQL loses its
  single-row ``MIN``/``MAX`` lookup, and MariaDB 11.8 returns wrong rows for a
  correlated ``HAVING`` subquery.

Which names are relations is decided on sqlglot's AST of the view (table
references that are not visible CTEs), never by scanning generated text for
words.
"""

from __future__ import annotations

import string
from dataclasses import replace
from functools import lru_cache
from typing import AbstractSet, Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from .engines import Dialect, UnsupportedMaterializedViewError
from .logical_ir import ViewSpec
from .sql_frontend import _tokenize_sql

_ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def pg_dollar_quote(body: str, tag: str = "") -> str:
    """``body`` as a PostgreSQL dollar-quoted literal.

    The delimiter is ``$tag$``, extended until its first occurrence after the
    opening one is the closing one, so no text of ``body`` (a view literal, a
    quoted identifier) can end it early. Every generated function body, ``DO``
    block and ``EXECUTE`` string is quoted here.
    """
    candidate = tag
    while True:
        delim = f"${candidate}$"
        # A body ending in "$tag" would close early together with the delimiter.
        if (body + delim).find(delim) == len(body):
            return f"{delim}{body}{delim}"
        candidate = f"{candidate}_" if candidate else "mv"


# --- PostgreSQL search_path ----------------------------------------------------


def pg_pinned_search_path(schemas: Sequence[str]) -> Optional[str]:
    """The ``search_path`` generated code runs with, from ``current_schemas(false)``.

    The registrant's effective schemas, concretely (``"$user"`` already expanded,
    missing schemas dropped), then ``pg_temp``: listed explicitly and last, so a
    session's temporary tables and types are searched after everything else.
    ``pg_catalog`` stays implicit (first) unless the registrant listed it.
    """
    kept = [s for s in schemas if not s.startswith("pg_temp")]
    if not kept:
        # Only ``pg_temp`` would create every object as a temporary one.
        return None
    quoted = [s if _pg_plain_name(s) else '"' + s.replace('"', '""') + '"' for s in kept]
    return ", ".join([*quoted, "pg_temp"])


def _pg_plain_name(name: str) -> bool:
    return bool(name) and name.isascii() and name.isidentifier() and name == name.lower() and name != "user"


# The same value computed by the server, for scripts applied by hand.
# With no usable schema the setting is left alone: a path of only ``pg_temp``
# would create every object as a temporary one.
_PG_PIN_EXPR = (
    "COALESCE((SELECT pg_catalog.string_agg(pg_catalog.quote_ident(p.s), ', ' ORDER BY p.n) || ', pg_temp' "
    "FROM pg_catalog.unnest(pg_catalog.current_schemas(false)) WITH ORDINALITY AS p(s, n) "
    "WHERE pg_catalog.left(p.s::pg_catalog.text, 7) OPERATOR(pg_catalog.<>) 'pg_temp'), "
    "pg_catalog.current_setting('search_path'))"
)
_PG_SAVED_PATH = "matview.saved_search_path"


def pg_script_pin_statements() -> Tuple[str, str]:
    """(first, last) statements of a hand-applied PostgreSQL script: pin the
    session's ``search_path`` (which ``SET search_path FROM CURRENT`` records in
    every generated function) and restore it."""
    return (
        f"SELECT pg_catalog.set_config('{_PG_SAVED_PATH}', pg_catalog.current_setting('search_path'), false), "
        f"pg_catalog.set_config('search_path', {_PG_PIN_EXPR}, false);",
        f"SELECT pg_catalog.set_config('search_path', pg_catalog.current_setting('{_PG_SAVED_PATH}'), false);",
    )


# --- Relation references -------------------------------------------------------
#
# Only the relations a view reads are bound, and only where sqlglot's AST has a
# table reference (`exp.Table` with a plain name, not a reference to a visible
# CTE). The generated statements are never scanned for words.


def _ast_root(sql: str, dialect: Dialect) -> sqlglot_exp.Expr:
    return sqlglot.parse_one(sql, read=dialect.value)


def relation_name(ident: sqlglot_exp.Expr, dialect: Dialect) -> str:
    """The name the engine looks up: PostgreSQL folds unquoted names to lower
    case (ASCII only); MySQL/MariaDB names are compared case-insensitively by
    the callers."""
    name = str(ident.this)
    if dialect == Dialect.POSTGRES and not ident.args.get("quoted"):
        return name.translate(_ASCII_FOLD)
    return name


def cte_key(ident: sqlglot_exp.Expr, dialect: Dialect) -> str:
    """``ident`` as CTE and relation names are compared: PostgreSQL keeps the
    case of a quoted name and 63 bytes; elsewhere case does not count."""
    return _key_of(relation_name(ident, dialect), dialect)


def _key_of(name: str, dialect: Dialect) -> str:
    """`cte_key` of a name already read as `relation_name` reads it."""
    return name.encode()[:63].decode(errors="ignore") if dialect == Dialect.POSTGRES else name.lower()


def _cte_name(cte: sqlglot_exp.Expr, dialect: Dialect) -> Optional[str]:
    alias = cte.args.get("alias")
    ident = alias.this if isinstance(alias, sqlglot_exp.TableAlias) else None
    return relation_name(ident, dialect) if isinstance(ident, sqlglot_exp.Identifier) else None


def _with_of(node: sqlglot_exp.Expr) -> Optional[sqlglot_exp.With]:
    w = node.args.get("with_", node.args.get("with"))
    return w if isinstance(w, sqlglot_exp.With) else None


def _visible_ctes(table: sqlglot_exp.Table, dialect: Dialect) -> Set[str]:
    """CTE names a relation reference at ``table`` resolves to: every name of an
    enclosing query's ``WITH`` list, but inside the list only the earlier
    members (all of them under ``WITH RECURSIVE``, and always on SQLite)."""
    names: Set[str] = set()
    child: sqlglot_exp.Expr = table
    node = table.parent
    while node is not None:
        if isinstance(node, sqlglot_exp.With):
            members = list(node.expressions)
            visible = members if node.args.get("recursive") or dialect == Dialect.SQLITE else members[: next(
                (i for i, m in enumerate(members) if m is child), len(members)
            )]
            names.update(n for n in (_cte_name(m, dialect) for m in visible) if n is not None)
        else:
            w = _with_of(node)
            if w is not None and child is not w:
                names.update(n for n in (_cte_name(m, dialect) for m in w.expressions) if n is not None)
        child, node = node, node.parent
    return names


def _relation_references(
    root: sqlglot_exp.Expr, dialect: Dialect, outer_ctes: AbstractSet[str] = frozenset()
) -> Iterator[Tuple[sqlglot_exp.Table, sqlglot_exp.Identifier, str]]:
    """``(table, name identifier, name)`` of every reference to a stored relation
    (not a CTE, not a function in ``FROM``) in ``root``."""
    for table in root.find_all(sqlglot_exp.Table):
        ident = table.this
        if not isinstance(ident, sqlglot_exp.Identifier):
            continue  # A function call in FROM (generate_series(...), unnest(...)).
        name = relation_name(ident, dialect)
        if table.args.get("db") is None and (name in outer_ctes or name in _visible_ctes(table, dialect)):
            continue
        yield table, ident, name


def view_relations(sql: str, dialect: Dialect) -> Tuple[str, ...]:
    """Names of the stored relations ``sql`` (a query) reads, as the engine looks
    them up (see `_relation_name`); CTE references excluded."""
    return tuple(sorted({name for _t, _i, name in _relation_references(_ast_root(sql, dialect), dialect)}))


def _written_identifier(ident: sqlglot_exp.Identifier, dialect: Dialect) -> str:
    q = '"' if dialect == Dialect.POSTGRES else "`"
    name = str(ident.this)
    return q + name.replace(q, q + q) + q if ident.args.get("quoted") else name


def _located(text: str, ident: sqlglot_exp.Identifier, offset: int) -> Tuple[int, int]:
    """``(start, end)`` (end exclusive) of ``ident`` in ``text``, as sqlglot
    recorded it; ValueError when that position does not hold the name (an edit
    would not be where the AST says)."""
    start, end = ident.meta.get("start"), ident.meta.get("end")
    written = _written_identifier(ident, Dialect.POSTGRES)
    quoted = bool(ident.args.get("quoted"))
    if (
        not isinstance(start, int)
        or not isinstance(end, int)
        or start < offset
        or (text[start : end + 1] if quoted else text[start : end + 1].lower()) != (written if quoted else written.lower())
    ):
        raise ValueError(f"cannot locate {written} in {text[offset : offset + 200]!r}")
    return start, end + 1


# --- Schema-qualified columns --------------------------------------------------
#
# A column written ``schema.table.column`` loses its schema in generated code,
# which reads the same columns from relations of that name that live in no
# schema (transition tables, staged rows). PostgreSQL finds ``schema.table``
# past any other item that merely exposes the name ``table``, while ``table``
# alone stops at the first one it sees. Which items each column can see is not
# modelled: such a view is refused when anything anywhere in the statement,
# other than ``schema.table`` itself without an alias, is named ``table``.

# Words that, written unquoted in ``FROM``, call a function of that name.
_PG_VALUE_FUNCTIONS = frozenset(
    "current_catalog current_date current_role current_schema current_time current_timestamp "
    "current_user localtime localtimestamp session_user system_user user".split()
)
# Calls whose ``FROM`` item is not named by the word written (``trim`` is
# ``btrim``, a cast takes the name of its operand or type).
_PG_RENAMED_CALLS = frozenset({"cast", "collation", "treat", "trim"})


def _compared_name(ident: sqlglot_exp.Identifier) -> str:
    """The name PostgreSQL compares: folded, and cut to NAMEDATALEN - 1 bytes."""
    return relation_name(ident, Dialect.POSTGRES).encode()[:63].decode(errors="ignore")


def _alias_identifier(item: sqlglot_exp.Expr) -> Optional[sqlglot_exp.Identifier]:
    alias = item.args.get("alias")
    this = alias.this if isinstance(alias, sqlglot_exp.TableAlias) else None
    return this if isinstance(this, sqlglot_exp.Identifier) else None


def _unaliased_functions(root: sqlglot_exp.Expr) -> Iterator[sqlglot_exp.Expr]:
    """The items of ``FROM`` lists that call a function and have no alias."""
    starts = [n.this for n in root.find_all(sqlglot_exp.From, sqlglot_exp.Join)]
    # A function in a table position (the first member of a parenthesized join).
    starts += [t for t in root.find_all(sqlglot_exp.Table) if not isinstance(t.this, sqlglot_exp.Identifier)]
    for item in starts:
        while isinstance(item, (sqlglot_exp.Lateral, sqlglot_exp.Subquery)) and _alias_identifier(item) is None:
            item = item.this
        if _alias_identifier(item) is not None:
            continue  # Named by its alias.
        if isinstance(item, sqlglot_exp.Table):
            if not isinstance(item.this, sqlglot_exp.Identifier):
                yield item
        elif not isinstance(item, (sqlglot_exp.Subquery, sqlglot_exp.Query, sqlglot_exp.Values, sqlglot_exp.Lateral)):
            yield item


def _function_item_name(item: sqlglot_exp.Expr, tokens: Sequence[Any]) -> Optional[str]:
    """The name of the ``FROM`` item of a function without an alias, or None
    when the AST does not record how the call is written."""
    func = item.this if isinstance(item, sqlglot_exp.Table) else item
    if isinstance(func, sqlglot_exp.Unnest):
        return "unnest"
    start = func.meta.get("start") if isinstance(func, sqlglot_exp.Expr) else None
    for token, following in zip(tokens, tokens[1:]):
        if token.start == start and following.token_type == SQLGlotTokenType.L_PAREN:
            if token.token_type == SQLGlotTokenType.IDENTIFIER:
                return str(token.text)
            name = str(token.text).translate(_ASCII_FOLD)
            return None if name in _PG_RENAMED_CALLS else name
    return None


def _compared_identifier(ident: sqlglot_exp.Identifier, dialect: Dialect) -> str:
    """The name compared with others: PostgreSQL's (see `_compared_name`);
    elsewhere without regard to case, which can only refuse more."""
    return _compared_name(ident) if dialect == Dialect.POSTGRES else str(ident.this).lower()


def _is_the_relation(
    table: sqlglot_exp.Table, schema: str, name: str, source_schemas: Mapping[str, str], dialect: Dialect
) -> bool:
    """Whether ``table``, a reference without an alias that is named ``name``,
    is the table ``schema.name`` (a CTE of that name is found by its own)."""
    db = table.args.get("db")
    if isinstance(db, sqlglot_exp.Identifier):
        return _compared_identifier(db, dialect) == schema
    if dialect == Dialect.POSTGRES and not table.this.args.get("quoted") and name in _PG_VALUE_FUNCTIONS:
        return False
    # With no catalog at hand (nothing is bound), the bare name is taken to be it.
    return not source_schemas or source_schemas.get(name) == schema


def _schema_qualified_columns(
    root: sqlglot_exp.Expr, dialect: Dialect
) -> Iterator[Tuple[str, str]]:
    """``(schema, table)``, as compared, of every column of ``root`` written
    ``[database.]schema.table.column``."""
    for column in root.find_all(sqlglot_exp.Column):
        db, tbl = column.args.get("db"), column.args.get("table")
        if isinstance(db, sqlglot_exp.Identifier) and isinstance(tbl, sqlglot_exp.Identifier):
            yield _compared_identifier(db, dialect), _compared_identifier(tbl, dialect)


def _engine_captures_itself(item: Optional[sqlglot_exp.Expr], schemas: AbstractSet[str], dialect: Dialect) -> bool:
    """Whether ``item`` (an aliased ``FROM`` item) is a stored table to whose
    alias MySQL, MariaDB and SQLite already resolve ``schema.alias.column``, so
    dropping the schema changes nothing. PostgreSQL never does."""
    if not isinstance(item, sqlglot_exp.Table) or not isinstance(item.this, sqlglot_exp.Identifier):
        return False
    db = item.args.get("db")
    if isinstance(db, sqlglot_exp.Identifier):
        return all(_compared_identifier(db, dialect) == schema for schema in schemas)
    ctes = {name.lower() for name in _visible_ctes(item, dialect)}
    return relation_name(item.this, dialect).lower() not in ctes


def _refuse_shadowed_qualified_columns(
    root: sqlglot_exp.Expr,
    text: str,
    source_schemas: Mapping[str, str],
    *,
    columns: Optional[Sequence[Tuple[str, str]]] = None,
    dialect: Dialect = Dialect.POSTGRES,
) -> None:
    """Refuse ``root`` (parsed from ``text``) when a column written
    ``schema.table.column`` could name something else once the schema is
    dropped (see above). ``columns`` limits the check to these
    ``(schema, table)`` pairs."""
    wanted: Dict[str, Set[str]] = {}
    for db, tbl in _schema_qualified_columns(root, dialect) if columns is None else columns:
        wanted.setdefault(tbl, set()).add(db)
    if not wanted:
        return

    def refuse(name: str, why: str) -> UnsupportedMaterializedViewError:
        schema = min(wanted[name])
        return UnsupportedMaterializedViewError(
            f"A column is written schema-qualified ({schema}.{name}.column) while {why}: maintenance code "
            f"drops the schema, so the column could name that item instead. Give the table an alias in FROM "
            f"and reference the alias (FROM {schema}.{name} AS {name}_src, then {name}_src.column)."
        )

    taken = "another FROM item (table, alias, subquery, join, function or CTE) is also named '{}'"
    # Every alias, of whatever kind of item, and every CTE name.
    for alias in root.find_all(sqlglot_exp.TableAlias):
        if isinstance(alias.this, sqlglot_exp.Identifier) and _compared_identifier(alias.this, dialect) in wanted:
            name = _compared_identifier(alias.this, dialect)
            if dialect == Dialect.POSTGRES or not _engine_captures_itself(alias.parent, wanted[name], dialect):
                raise refuse(name, taken.format(name))
    # Tables and CTE references known by their own name.
    for table in root.find_all(sqlglot_exp.Table):
        if isinstance(table.this, sqlglot_exp.Identifier) and _alias_identifier(table) is None:
            name = _compared_identifier(table.this, dialect)
            if not all(
                _is_the_relation(table, schema, name, source_schemas, dialect) for schema in wanted.get(name, ())
            ):
                raise refuse(name, taken.format(name))
    # Elsewhere a function in FROM needs an alias, or is named by its text.
    functions = list(_unaliased_functions(root)) if dialect == Dialect.POSTGRES else []
    if not functions:
        return
    tokens = _tokenize_sql(text, read="postgres", commands=False)
    for item in functions:
        found = _function_item_name(item, tokens)
        if found is None:
            name = min(wanted)
            raise refuse(name, f"a function in FROM without an alias may also be named '{name}' (or give it an alias)")
        if found in wanted:
            raise refuse(found, taken.format(found))


# --- Plain-view inlining -------------------------------------------------------
#
# A referenced plain view becomes a derived table named like it, which no
# schema qualifies: a column written ``schema.view.column`` loses its schema,
# and the relations the view reads move to where the outer query's CTEs are
# visible.


def refuse_captured_view_columns(
    sql: str, dialect: Dialect, current_schema: Optional[str], views: Optional[AbstractSet[str]] = None
) -> None:
    """Refuse ``sql``, before the schemas of its columns are dropped, when one
    could then name another item. ``views``: the lower-cased names (``view`` of
    ``current_schema``, or ``schema.view``) of the plain views to be inlined;
    None for a plain view's own body, which loses every ``current_schema``."""
    try:
        root = _ast_root(sql, dialect)
    except sqlglot.errors.SqlglotError as exc:
        raise UnsupportedMaterializedViewError(
            f"The names of the query could not be checked before inlining its plain views ({exc})."
        ) from exc
    current = current_schema.lower() if current_schema else None

    def stripped(db: str, table: str) -> bool:
        if views is None:
            return db.lower() == current
        return f"{db}.{table}".lower() in views or (db.lower() == current and table.lower() in views)

    columns = [(db, tbl) for db, tbl in _schema_qualified_columns(root, dialect) if stripped(db, tbl)]
    # With a current schema, a bare name is the relation of that schema.
    sources = {tbl: db for db, tbl in columns if db.lower() == current} if current else {}
    _refuse_shadowed_qualified_columns(root, sql, sources, columns=columns, dialect=dialect)


def cte_reads_own_name(cte: sqlglot_exp.CTE, dialect: Dialect) -> bool:
    """Whether the body of ``cte`` reads its own name, unqualified and not
    hidden by a ``WITH`` inside the body."""
    alias = cte.args.get("alias")
    if not isinstance(alias, sqlglot_exp.TableAlias) or not isinstance(alias.this, sqlglot_exp.Identifier):
        return False
    own = cte_key(alias.this, dialect)
    for table in cte.this.find_all(sqlglot_exp.Table):
        ident = table.this
        if not isinstance(ident, sqlglot_exp.Identifier) or table.args.get("db") is not None:
            continue
        if cte_key(ident, dialect) != own:
            continue
        node = table.parent
        while node is not None and node is not cte:
            nested = _with_of(node)
            if nested is not None and own in {_key_of(_cte_name(m, dialect) or "", dialect) for m in nested.expressions}:
                break
            node = node.parent
        else:
            return True
    return False


def _referenced_names(body: sqlglot_exp.Expr, dialect: Dialect) -> Set[str]:
    """The unqualified relations ``body`` reads, as `cte_key` compares them,
    SQLite's ``x IN table`` included."""
    names = {cte_key(ident, dialect) for table, ident, _n in _relation_references(body, dialect) if table.args.get("db") is None}
    for node in body.find_all(sqlglot_exp.In):
        field = node.args.get("field")
        if isinstance(field, sqlglot_exp.Column) and not field.table:
            names.add(field.name.lower())
    return names


def hidden_by_ctes(body: sqlglot_exp.Expr, ctes: AbstractSet[str], dialect: Dialect) -> Set[str]:
    """The relations a plain view's ``body`` reads that a CTE of ``ctes``
    (`cte_key` of the names visible where it is inlined) would stand in for."""
    return _referenced_names(body, dialect) & ctes


def rename_ctes(root: sqlglot_exp.Expr, names: AbstractSet[str], dialect: Dialect) -> None:
    """Give every CTE of ``root`` whose `cte_key` is in ``names`` a name nothing
    else in ``root`` has; references to it keep the old name as their alias, so
    columns are written as before."""
    for node in root.find_all(sqlglot_exp.In):
        field = node.args.get("field")
        if isinstance(field, sqlglot_exp.Column) and field.name.lower() in names:
            raise UnsupportedMaterializedViewError(
                f"CTE {field.name!r} hides a table that an inlined plain view reads, and is used as "
                f"`IN {field.name}`; rename the CTE."
            )
    taken = {_key_of(str(i.this), dialect).lower() for i in root.find_all(sqlglot_exp.Identifier)}
    fresh: Dict[str, str] = {}
    for name in sorted(names):
        suffix, n = "_cte", 1
        while True:
            # The suffix stays within the 63 bytes PostgreSQL compares.
            new = name.encode()[: 63 - len(suffix)].decode(errors="ignore") + suffix
            if new.lower() not in taken:
                break
            n += 1
            suffix = f"_cte{n}"
        taken.add(new.lower())
        fresh[name] = new
    references = [
        (table, key)
        for table in root.find_all(sqlglot_exp.Table)
        if isinstance(table.this, sqlglot_exp.Identifier)
        and table.args.get("db") is None
        and (key := cte_key(table.this, dialect)) in names
        and key in {_key_of(v, dialect) for v in _visible_ctes(table, dialect)}
    ]
    for table, key in references:
        if _alias_identifier(table) is None:
            table.set("alias", sqlglot_exp.TableAlias(this=table.this.copy()))
        table.set("this", sqlglot_exp.to_identifier(fresh[key], quoted=bool(table.this.args.get("quoted"))))
    for cte in root.find_all(sqlglot_exp.CTE):
        alias = cte.args.get("alias")
        if not isinstance(alias, sqlglot_exp.TableAlias):
            continue
        ident = alias.this
        if isinstance(ident, sqlglot_exp.Identifier) and cte_key(ident, dialect) in fresh:
            alias.set("this", sqlglot_exp.to_identifier(fresh[cte_key(ident, dialect)], quoted=ident.quoted))


def _qualify_relations(
    sql: str, source_schemas: Mapping[str, str], outer_ctes: AbstractSet[str], prefix: str = ""
) -> str:
    """``sql`` with each unqualified reference to a relation of ``source_schemas``
    (``{name: schema}``) prefixed with its schema, at the position sqlglot
    recorded for the name.

    A column written ``[database.]schema.table.column`` is left with the table
    name only; a statement where that could name something else is refused (see
    above)."""
    text = prefix + sql
    root = _ast_root(text, Dialect.POSTGRES)
    edits: List[Tuple[int, int, str]] = []
    for table, ident, name in _relation_references(root, Dialect.POSTGRES, outer_ctes):
        schema = source_schemas.get(name)
        if schema is None or table.args.get("db") is not None:
            continue
        at, _ = _located(text, ident, len(prefix))
        edits.append((at, at, '"' + schema.replace('"', '""') + '".'))
    _refuse_shadowed_qualified_columns(root, text, source_schemas)
    for column in root.find_all(sqlglot_exp.Column):
        db, tbl = column.args.get("db"), column.args.get("table")
        if isinstance(db, sqlglot_exp.Identifier) and isinstance(tbl, sqlglot_exp.Identifier):
            catalog = column.args.get("catalog")
            first = catalog if isinstance(catalog, sqlglot_exp.Identifier) else db
            edits.append((_located(text, first, len(prefix))[0], _located(text, tbl, len(prefix))[0], ""))
    out = sql
    for start, end, new in sorted(edits, reverse=True):
        out = out[: start - len(prefix)] + new + out[end - len(prefix) :]
    return out


def qualify_pg_query(sql: str, source_schemas: Mapping[str, str]) -> str:
    """``sql`` (one statement) with every unqualified read of a relation of
    ``source_schemas`` (``{name: schema}``, exact catalog names) prefixed with
    its schema; nothing else changes."""
    return _qualify_query(sql, tuple(sorted(source_schemas.items())))


@lru_cache(maxsize=4096)
def _qualify_query(sql: str, sources: Tuple[Tuple[str, str], ...]) -> str:
    return _qualify_relations(sql, dict(sources), frozenset())


@lru_cache(maxsize=4096)
def _qualify_fragment(sql: str, sources: Tuple[Tuple[str, str], ...], outer_ctes: FrozenSet[str]) -> str:
    try:
        return _qualify_relations(sql, dict(sources), outer_ctes, prefix="SELECT ")
    except sqlglot.errors.SqlglotError:
        # Not an expression (a bare column list item): it reads no relation.
        return sql


def qualify_pg_view_sources(view: ViewSpec, source_schemas: Mapping[str, str]) -> ViewSpec:
    """``view`` with every read of a table of ``source_schemas``
    (``{table: schema}``, exact catalog names) schema-qualified, in the query
    text and in every fragment derived from it, so all code generated from it
    reads the tables the view read at registration. ``original_select_sql``
    keeps the definition as written.

    Decided on sqlglot's AST: only table references (``FROM``/``JOIN``/derived
    and subquery sources), never column qualifiers, aliases, CTE references or
    names of other kinds of objects."""
    sources = tuple(sorted(source_schemas.items()))
    try:
        if not sources:
            # Nothing to bind, but a column written schema-qualified past an
            # item of the same name is not maintained either way.
            if view.raw_select_sql:
                try:
                    root = _ast_root(view.raw_select_sql, Dialect.POSTGRES)
                except sqlglot.errors.SqlglotError:
                    return view  # Nothing is rewritten.
                _refuse_shadowed_qualified_columns(root, view.raw_select_sql, {})
            return view
        raw = _qualify_query(view.raw_select_sql, sources) if view.raw_select_sql else view.raw_select_sql
    except UnsupportedMaterializedViewError as exc:
        raise UnsupportedMaterializedViewError(f"View '{view.view_name}': {exc}") from exc
    except (sqlglot.errors.SqlglotError, ValueError) as exc:
        # Fail closed: maintenance must not read a table the view did not.
        raise UnsupportedMaterializedViewError(
            f"View '{view.view_name}': the tables its query reads could not be located in its text ({exc}), "
            f"so its maintenance cannot be bound to them. Simplify the construct named."
        ) from exc
    # It parsed just above, so this cannot fail.
    top = _with_of(_ast_root(view.raw_select_sql, Dialect.POSTGRES)) if view.raw_select_sql else None
    outer = frozenset(
        n for n in (_cte_name(m, Dialect.POSTGRES) for m in (top.expressions if top else ())) if n is not None
    )

    def frag(text: Optional[str]) -> Optional[str]:
        return _qualify_fragment(text, sources, outer) if text else text

    items = tuple(
        replace(
            it,
            raw_expr=frag(it.raw_expr) or it.raw_expr,
            arg_expr=frag(it.arg_expr),
            extra_args=frag(it.extra_args),
            filter_where=frag(it.filter_where),
        )
        for it in view.select_items
    )
    bound = replace(
        view,
        raw_select_sql=raw,
        select_items=items,
        where_clause=frag(view.where_clause),
        having_clause=frag(view.having_clause),
        group_by_cols=tuple(frag(g) or g for g in view.group_by_cols),
        joins=tuple(replace(j, on_condition=frag(j.on_condition)) for j in view.joins),
    )
    if bound == view:
        return view
    # What the catalog, plans and suggested rewrites show: the definition as written.
    return replace(bound, original_select_sql=view.original_select_sql or view.raw_select_sql)


def _mysql_quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def mysql_creates_temporary_table(ddl: str) -> bool:
    """Whether ``SHOW CREATE TABLE`` described a ``TEMPORARY`` table."""
    words = [str(t.text).upper() for t in _tokenize_sql(ddl, read="mysql", commands=False)[:2]]
    return words == ["CREATE", "TEMPORARY"]


def _mysql_shadow_check(table: str) -> str:
    # Joins the table with itself under a false condition: reads and locks no
    # rows and takes no snapshot. MySQL fails it with error 1137, "Can't reopen
    # table: <alias>", when the name is a temporary table.
    first, second = (_mysql_quote(f"mv{n} temporary table hides {table}"[:64]) for n in (1, 2))
    quoted = _mysql_quote(table)
    return f"DO (SELECT 1 FROM {quoted} AS {first}, {quoted} AS {second} WHERE FALSE);"


def _mysql_literal(text: str) -> str:
    """``text`` as a literal a trigger reads the same under every ``sql_mode``
    (it keeps the registering session's). A backslash is an escape or itself
    depending on ``NO_BACKSLASH_ESCAPES``, so a text with one is written in hex;
    doubled quotes mean one quote in every mode. ``utf8mb3`` holds every name."""
    if "\\" in text:
        return f"_utf8mb3 X'{text.encode().hex()}'"
    return "'" + text.replace("'", "''") + "'"


def _mariadb_shadow_check(table: str) -> str:
    # MariaDB 11.2+ lists the session's temporary tables. ``DATABASE()`` is the
    # trigger's database, whatever the writer's current one is. One lookup per
    # table: equality on TABLE_SCHEMA and TABLE_NAME reads only that table's
    # entry, while an IN list makes MariaDB list the whole database (measured on
    # 11.8: 1.46 s against 0.28 s for three tables x 10k rows next to 200 tables).
    message = f"matview: a TEMPORARY table hides {table}"[:128]
    return (
        "IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
        f"AND TABLE_NAME = {_mysql_literal(table)} AND TABLE_TYPE = 'TEMPORARY') THEN "
        f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = {_mysql_literal(message)}; END IF;"
    )


def _trigger_body(ddl: str) -> Tuple[int, FrozenSet[str]]:
    """``(offset just after the BEGIN opening the body, the lower-cased words
    and quoted names of the body)`` of a generated trigger, from its tokens:
    the body starts at the first unquoted ``BEGIN`` (the header before it holds
    only quoted names and keywords). Generated text the tokenizer cannot read
    is refused (view text it cannot read already was, at parsing)."""
    try:
        tokens = _tokenize_sql(ddl, read="mysql", commands=False)
    except sqlglot.errors.TokenError as exc:
        raise UnsupportedMaterializedViewError(
            f"A generated MySQL trigger could not be tokenized to add its temporary-table check ({exc})."
        ) from exc
    for i, tok in enumerate(tokens):
        if ddl[tok.start] not in "`'\"" and str(tok.text).upper() == "BEGIN":
            return tok.end + 1, frozenset(str(t.text).lower() for t in tokens[i + 1 :])
    raise ValueError(f"MySQL trigger without a BEGIN block: {ddl[:80]!r}")


@lru_cache(maxsize=1024)
def _guard_trigger(ddl: str, relations: Tuple[str, ...], mariadb: bool) -> str:
    at, names = _trigger_body(ddl)
    # Of the relations decided at generation, those the body names: a table the
    # body never names is never opened by it, whatever hides it. A relation
    # named only as a column or alias is checked too, which costs a lookup but
    # never wrongly fails a write (it is a table the view or matview uses).
    checked = [t for t in relations if t.lower() in names]
    if not checked:
        return ddl
    check = _mariadb_shadow_check if mariadb else _mysql_shadow_check
    return ddl[:at] + "".join(f"\n    {check(t)}" for t in checked) + ddl[at:]


def guard_mysql_temporary_tables(
    trigger_ddls: Sequence[str], relations: Sequence[str], *, mariadb: bool = False
) -> List[str]:
    """``trigger_ddls`` each starting with a check that fails the write when a
    ``TEMPORARY`` table of the writer's session hides one of ``relations``: the
    tables the view reads and the matview's own tables, as decided when the
    plan was generated (the trigger text only narrows them), that the trigger's
    body names. ``mariadb`` selects the MariaDB (11.2+) form."""
    seen: dict[str, str] = {}
    for name in relations:
        if name:
            seen.setdefault(name.lower(), name)
    named = tuple(sorted(seen.values()))
    return [_guard_trigger(ddl, named, mariadb) for ddl in trigger_ddls]


__all__: Tuple[str, ...] = (
    "cte_key",
    "cte_reads_own_name",
    "guard_mysql_temporary_tables",
    "hidden_by_ctes",
    "mysql_creates_temporary_table",
    "pg_dollar_quote",
    "pg_pinned_search_path",
    "pg_script_pin_statements",
    "qualify_pg_query",
    "qualify_pg_view_sources",
    "refuse_captured_view_columns",
    "rename_ctes",
    "view_relations",
)
