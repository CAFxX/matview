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

import hashlib
import string
from dataclasses import replace
from functools import lru_cache
from typing import AbstractSet, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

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
    return sqlglot.parse_one(sql, read="postgres" if dialect == Dialect.POSTGRES else "mysql")


def relation_name(ident: sqlglot_exp.Expr, dialect: Dialect) -> str:
    """The name the engine looks up: PostgreSQL folds unquoted names to lower
    case (ASCII only); MySQL/MariaDB names are compared case-insensitively by
    the callers."""
    name = str(ident.this)
    if dialect == Dialect.POSTGRES and not ident.args.get("quoted"):
        return name.translate(_ASCII_FOLD)
    return name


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
    members (all of them under ``WITH RECURSIVE``)."""
    names: Set[str] = set()
    child: sqlglot_exp.Expr = table
    node = table.parent
    while node is not None:
        if isinstance(node, sqlglot_exp.With):
            members = list(node.expressions)
            visible = members if node.args.get("recursive") else members[: next(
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
# schema (transition tables, staged rows). Dropping it must not change which
# relation the column names: PostgreSQL finds ``schema.table`` past any inner
# item that merely exposes the name ``table`` (an alias, a CTE or derived table,
# a function), while ``table`` alone stops at the first one. Such items are
# given another alias, in their declaration and in every reference to them.


def _from_members(item: sqlglot_exp.Expr) -> Iterator[sqlglot_exp.Expr]:
    """The items ``item`` of a ``FROM`` list puts in scope: itself, or the
    members of a parenthesized join without an alias."""
    inner = item
    while isinstance(inner, sqlglot_exp.Subquery) and inner.args.get("alias") is None:
        inner = inner.this
    if inner is not item and not isinstance(inner, (sqlglot_exp.Table, sqlglot_exp.Subquery)):
        return  # A derived table without an alias exposes no name.
    yield inner
    for join in inner.args.get("joins") or () if isinstance(inner, sqlglot_exp.Table) else ():
        yield from _from_members(join.this)


def _exposed_name(item: sqlglot_exp.Expr) -> Optional[str]:
    """The name a column qualifier finds ``item`` of a ``FROM`` list by."""
    alias = item.args.get("alias")
    if isinstance(alias, sqlglot_exp.TableAlias) and isinstance(alias.this, sqlglot_exp.Identifier):
        return relation_name(alias.this, Dialect.POSTGRES)
    if isinstance(item, sqlglot_exp.Table) and isinstance(item.this, sqlglot_exp.Identifier):
        return relation_name(item.this, Dialect.POSTGRES)
    function = item.this if isinstance(item, (sqlglot_exp.Table, sqlglot_exp.Lateral)) else item
    if isinstance(function, (sqlglot_exp.Func, sqlglot_exp.Unnest)):
        # A function without an alias is known by its own name.
        written = _tokenize_sql(function.sql(dialect="postgres"), read="postgres", commands=False)
        return str(written[0].text).lower()
    return None


def _items_named(ref: sqlglot_exp.Expr, name: str) -> Iterator[sqlglot_exp.Expr]:
    """The ``FROM`` items exposing ``name`` that the column ``ref`` can see,
    those of the innermost query first."""
    below, child, node = ref, ref, ref.parent
    while node is not None:
        if isinstance(node, sqlglot_exp.Table) and isinstance(child, sqlglot_exp.Join):
            # An ON clause inside a parenthesized join sees the members up to its own.
            joins = list(node.args.get("joins") or ())
            at = next(i for i, j in enumerate(joins) if j is child) + 1
            members = [node, *(m for j in joins[:at] for m in _from_members(j.this))]
            yield from (m for m in members if _exposed_name(m) == name)
        elif isinstance(node, sqlglot_exp.Select):
            source = node.args.get("from_", node.args.get("from"))
            joins = list(node.args.get("joins") or ())
            items = [source.this] if isinstance(source, sqlglot_exp.From) else []
            items += [j.this for j in joins]
            if isinstance(child, (sqlglot_exp.With, sqlglot_exp.From)):
                items = []
            elif isinstance(child, sqlglot_exp.Join):
                at = next(i for i, j in enumerate(joins) if j is child) + 1
                body = below
                while isinstance(body, sqlglot_exp.Subquery):
                    body = body.this
                grouped = isinstance(below, sqlglot_exp.Subquery) and isinstance(body, sqlglot_exp.Table)
                if below.arg_key == "on" or grouped:
                    items = items[: at + 1]
                elif isinstance(below, sqlglot_exp.Subquery):
                    items = []  # A derived table sees no sibling.
                else:
                    items = items[:at]  # LATERAL and functions see earlier ones.
            for item in items:
                for member in _from_members(item):
                    if _exposed_name(member) == name:
                        yield member
        below, child, node = child, node, node.parent


def _is_relation(
    item: sqlglot_exp.Expr, schema: str, name: str, source_schemas: Mapping[str, str], outer_ctes: AbstractSet[str]
) -> bool:
    """Whether ``item``, which exposes ``name``, is the table ``schema.name``
    itself, without an alias."""
    if not isinstance(item, sqlglot_exp.Table) or item.args.get("alias") is not None:
        return False
    if not isinstance(item.this, sqlglot_exp.Identifier):
        return False
    db = item.args.get("db")
    if db is not None:
        return relation_name(db, Dialect.POSTGRES) == schema
    if name in outer_ctes or name in _visible_ctes(item, Dialect.POSTGRES):
        return False
    return source_schemas.get(name, schema) == schema


def _inner_alias(name: str) -> str:
    alias = f"mv_inner_{name}"
    if len(alias.encode()) > 63:  # NAMEDATALEN - 1
        alias = f"mv_inner_{hashlib.sha256(name.encode()).hexdigest()[:32]}"
    return alias


def _unshadow_edits(
    root: sqlglot_exp.Expr,
    text: str,
    offset: int,
    source_schemas: Mapping[str, str],
    outer_ctes: AbstractSet[str],
) -> List[Tuple[int, int, str]]:
    """Edits of ``text`` that rename every ``FROM`` item standing between a
    schema-qualified column of ``root`` and the relation it names."""
    renamed: Dict[int, Tuple[sqlglot_exp.Expr, str]] = {}
    for column in root.find_all(sqlglot_exp.Column):
        db, tbl = column.args.get("db"), column.args.get("table")
        if not isinstance(db, sqlglot_exp.Identifier) or not isinstance(tbl, sqlglot_exp.Identifier):
            continue
        name, schema = relation_name(tbl, Dialect.POSTGRES), relation_name(db, Dialect.POSTGRES)
        for item in _items_named(column, name):
            if _is_relation(item, schema, name, source_schemas, outer_ctes):
                break
            renamed[id(item)] = (item, name)
    if not renamed:
        return []
    names = {name for _item, name in renamed.values()}
    taken = {relation_name(i, Dialect.POSTGRES) for i in root.find_all(sqlglot_exp.Identifier)}

    def refuse(name: str, why: str) -> UnsupportedMaterializedViewError:
        return UnsupportedMaterializedViewError(
            f"A column is written schema-qualified past an inner FROM item that also exposes the name "
            f"'{name}', and that item cannot be renamed for maintenance ({why}). Give the inner item "
            f"an alias of its own (e.g. AS {name}_inner) and use it in its references."
        )

    edits: List[Tuple[int, int, str]] = []
    for item, name in renamed.values():
        new = _inner_alias(name)
        if new in taken:
            raise refuse(name, f"the query already uses the name {new}")
        quoted = '"' + new.replace('"', '""') + '"'
        alias = item.args.get("alias")
        if isinstance(alias, sqlglot_exp.TableAlias) and isinstance(alias.this, sqlglot_exp.Identifier):
            edits.append((*_located(text, alias.this, offset), quoted))
        elif isinstance(item, sqlglot_exp.Table) and isinstance(item.this, sqlglot_exp.Identifier) and not item.db:
            end = _located(text, item.this, offset)[1]
            edits.append((end, end, f" AS {quoted}"))
        else:
            raise refuse(name, "it has no alias to change")
    for column in root.find_all(sqlglot_exp.Column):
        tbl = column.args.get("table")
        if tbl is None:
            if isinstance(column.this, sqlglot_exp.Identifier) and relation_name(column.this, Dialect.POSTGRES) in names:
                name = relation_name(column.this, Dialect.POSTGRES)
                raise refuse(name, f"the bare word {name} may stand for its whole row")
            continue
        if column.args.get("db") is not None or not isinstance(tbl, sqlglot_exp.Identifier):
            continue
        name = relation_name(tbl, Dialect.POSTGRES)
        if name in names and id(next(_items_named(column, name), None)) in renamed:
            edits.append((*_located(text, tbl, offset), '"' + _inner_alias(name).replace('"', '""') + '"'))
    return edits


def _qualify_relations(
    sql: str, source_schemas: Mapping[str, str], outer_ctes: AbstractSet[str], prefix: str = ""
) -> str:
    """``sql`` with each unqualified reference to a relation of ``source_schemas``
    (``{name: schema}``) prefixed with its schema, at the position sqlglot
    recorded for the name.

    A column written ``[database.]schema.table.column`` is left with the table
    name only, after renaming whatever would capture it (see above)."""
    text = prefix + sql
    root = _ast_root(text, Dialect.POSTGRES)
    edits: List[Tuple[int, int, str]] = []
    for table, ident, name in _relation_references(root, Dialect.POSTGRES, outer_ctes):
        schema = source_schemas.get(name)
        if schema is None or table.args.get("db") is not None:
            continue
        at, _ = _located(text, ident, len(prefix))
        edits.append((at, at, '"' + schema.replace('"', '""') + '".'))
    edits += _unshadow_edits(root, text, len(prefix), source_schemas, outer_ctes)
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
    if not source_schemas:
        return view
    sources = tuple(sorted(source_schemas.items()))
    try:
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
    "guard_mysql_temporary_tables",
    "mysql_creates_temporary_table",
    "pg_dollar_quote",
    "pg_pinned_search_path",
    "pg_script_pin_statements",
    "qualify_pg_query",
    "qualify_pg_view_sources",
    "view_relations",
)
