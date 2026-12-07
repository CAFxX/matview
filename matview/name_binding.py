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


def _located(
    text: str, ident: sqlglot_exp.Identifier, offset: int, dialect: Dialect = Dialect.POSTGRES
) -> Tuple[int, int]:
    """``(start, end)`` (end exclusive) of ``ident`` in ``text``, as sqlglot
    recorded it; ValueError when that position does not hold the name (an edit
    would not be where the AST says)."""
    start, end = ident.meta.get("start"), ident.meta.get("end")
    written = _written_identifier(ident, dialect)
    quoted = bool(ident.args.get("quoted"))
    alt_written = (
        _written_identifier(ident, Dialect.POSTGRES)
        if quoted and dialect == Dialect.MYSQL
        else None
    )
    if (
        not isinstance(start, int)
        or not isinstance(end, int)
        or start < offset
        or (
            (text[start : end + 1] != written and (alt_written is None or text[start : end + 1] != alt_written))
            if quoted
            else text[start : end + 1].lower() != written.lower()
        )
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


_PG_SPECIAL_SYNTAX_ITEM_NAMES: Tuple[Tuple[type, FrozenSet[str]], ...] = (
    (sqlglot_exp.Substring, frozenset({"substring"})),
    (sqlglot_exp.Overlay, frozenset({"overlay"})),
    (sqlglot_exp.Normalize, frozenset({"normalize"})),
    (sqlglot_exp.Ceil, frozenset({"ceil"})),
    (sqlglot_exp.Floor, frozenset({"floor"})),
    (sqlglot_exp.Chr, frozenset({"chr", "char"})),
    (sqlglot_exp.Initcap, frozenset({"initcap"})),
    (sqlglot_exp.StrPosition, frozenset({"position"})),
    (sqlglot_exp.Extract, frozenset({"extract", "date_part"})),
)


def _quoted_call_spellings(tokens: Sequence[Any], folded_keywords: FrozenSet[str]) -> Set[str]:
    """Return verbatim spellings of double-quoted call tokens matching ``folded_keywords``.

    sqlglot dispatches quoted calls like ``"TRIM"(...)`` or ``"CEIL"(...)`` through
    ``FUNCTION_PARSERS`` without setting ``meta['start']``; PostgreSQL preserves their
    quoted spelling as the ``FROM`` item name.
    """
    out: Set[str] = set()
    for token, following in zip(tokens, tokens[1:]):
        if (
            token.token_type == SQLGlotTokenType.IDENTIFIER
            and following.token_type == SQLGlotTokenType.L_PAREN
            and str(token.text).translate(_ASCII_FOLD) in folded_keywords
        ):
            out.add(str(token.text))
    return out


def _function_item_names(item: sqlglot_exp.Expr, tokens: Sequence[Any]) -> Optional[FrozenSet[str]]:
    """The possible PostgreSQL ``FROM`` item name(s) of a function without an
    alias, or None when the item name cannot be bounded safely."""
    func = item.this if isinstance(item, sqlglot_exp.Table) else item
    if isinstance(func, sqlglot_exp.Unnest):
        return frozenset({"unnest"})
    start = func.meta.get("start") if isinstance(func, sqlglot_exp.Expr) else None
    if start is not None:
        for token, following in zip(tokens, tokens[1:]):
            if token.start == start and following.token_type == SQLGlotTokenType.L_PAREN:
                if token.token_type == SQLGlotTokenType.IDENTIFIER:
                    return frozenset({str(token.text)})
                name = str(token.text).translate(_ASCII_FOLD)
                if name == "trim":
                    break
                return None if name in _PG_RENAMED_CALLS else frozenset({name})
    if isinstance(func, sqlglot_exp.Trim):
        quoted = _quoted_call_spellings(tokens, frozenset({"trim"}))
        if isinstance(item, sqlglot_exp.Table) and item.args.get("db") is not None:
            return frozenset({"trim", *quoted})
        pos = str(func.args.get("position") or "").upper()
        if pos == "LEADING":
            return frozenset({"ltrim", *quoted})
        if pos == "TRAILING":
            return frozenset({"rtrim", *quoted})
        return frozenset({"btrim", *quoted})
    for cls, names in _PG_SPECIAL_SYNTAX_ITEM_NAMES:
        if isinstance(func, cls):
            quoted = _quoted_call_spellings(tokens, names)
            return names | quoted if quoted else names
    return None


def _is_the_relation(
    table: sqlglot_exp.Table, schema: str, name: str, source_schemas: Mapping[str, str]
) -> bool:
    """Whether ``table``, a reference without an alias that is named ``name``,
    is the table ``schema.name`` (a CTE of that name is found by its own)."""
    db = table.args.get("db")
    if isinstance(db, sqlglot_exp.Identifier):
        return _compared_name(db) == schema
    if not table.this.args.get("quoted") and name in _PG_VALUE_FUNCTIONS:
        return False
    # With no catalog at hand (nothing is bound), the bare name is taken to be it.
    return not source_schemas or source_schemas.get(name) == schema


def _refuse_shadowed_qualified_columns(
    root: sqlglot_exp.Expr, text: str, source_schemas: Mapping[str, str]
) -> None:
    """Refuse ``root`` (parsed from ``text``) when a column written
    ``schema.table.column`` could name something else once the schema is
    dropped (see above)."""
    wanted: Dict[str, Set[str]] = {}
    for column in root.find_all(sqlglot_exp.Column):
        db, tbl = column.args.get("db"), column.args.get("table")
        if isinstance(db, sqlglot_exp.Identifier) and isinstance(tbl, sqlglot_exp.Identifier):
            wanted.setdefault(_compared_name(tbl), set()).add(_compared_name(db))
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
        if isinstance(alias.this, sqlglot_exp.Identifier) and _compared_name(alias.this) in wanted:
            name = _compared_name(alias.this)
            raise refuse(name, taken.format(name))
    # Tables and CTE references known by their own name.
    for table in root.find_all(sqlglot_exp.Table):
        if isinstance(table.this, sqlglot_exp.Identifier) and _alias_identifier(table) is None:
            name = _compared_name(table.this)
            if not all(_is_the_relation(table, schema, name, source_schemas) for schema in wanted.get(name, ())):
                raise refuse(name, taken.format(name))
    functions = list(_unaliased_functions(root))
    if not functions:
        return
    tokens = _tokenize_sql(text, read="postgres", commands=False)
    for item in functions:
        found = _function_item_names(item, tokens)
        if found is None:
            name = min(wanted)
            raise refuse(name, f"a function in FROM without an alias may also be named '{name}' (or give it an alias)")
        conflict = found & wanted.keys()
        if conflict:
            hit = min(conflict)
            raise refuse(hit, taken.format(hit))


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
            edits.append(
                (
                    _located(text, first, len(prefix), Dialect.POSTGRES)[0],
                    _located(text, tbl, len(prefix), Dialect.POSTGRES)[0],
                    "",
                )
            )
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


def _refuse_shadowed_mysql_qualified_columns(root: sqlglot_exp.Expr) -> None:
    """Refuse ``root`` when a MySQL/MariaDB database-qualified column
    (``db.table.column``) could bind to a different item once ``db.`` is
    dropped."""
    wanted: Dict[str, Set[str]] = {}
    for column in root.find_all(sqlglot_exp.Column):
        db, tbl = column.args.get("db"), column.args.get("table")
        if isinstance(db, sqlglot_exp.Identifier) and isinstance(tbl, sqlglot_exp.Identifier):
            wanted.setdefault(str(tbl.this).lower(), set()).add(str(db.this).lower())
    if not wanted:
        return

    def refuse(name: str, why: str) -> UnsupportedMaterializedViewError:
        db_name = min(wanted[name])
        return UnsupportedMaterializedViewError(
            f"A column is written database-qualified ({db_name}.{name}.column) while {why}: maintenance code "
            f"drops the database qualifier, so the column could name that item instead. Give the table an alias "
            f"in FROM and reference the alias (FROM {db_name}.{name} AS {name}_src, then {name}_src.column)."
        )

    taken = "another FROM item (table, alias, subquery, join or CTE) is also named '{}'"
    for name, dbs in wanted.items():
        if len(dbs) > 1:
            raise refuse(name, f"multiple databases qualify a table named '{name}'")
    for alias in root.find_all(sqlglot_exp.TableAlias):
        if isinstance(alias.this, sqlglot_exp.Identifier):
            al_low = str(alias.this.this).lower()
            if al_low in wanted:
                raise refuse(al_low, taken.format(al_low))
    # Track unaliased Table nodes per enclosing Select scope so disjoint UNION ALL
    # branches or sibling subqueries reading `db.t` are allowed, while same-scope
    # duplicates (self-join) or nested correlated scopes reading `t` are refused.
    tables_by_select: Dict[int, Dict[str, int]] = {}
    select_parents: Dict[int, Optional[int]] = {}

    def _enclosing_select(node: sqlglot_exp.Expr) -> Optional[sqlglot_exp.Select]:
        cur = node.parent
        while cur is not None:
            if isinstance(cur, sqlglot_exp.Select):
                return cur
            cur = cur.parent
        return None

    for sel in root.find_all(sqlglot_exp.Select):
        parent_sel = _enclosing_select(sel)
        select_parents[id(sel)] = id(parent_sel) if parent_sel is not None else None

    for table in root.find_all(sqlglot_exp.Table):
        if isinstance(table.this, sqlglot_exp.Identifier) and _alias_identifier(table) is None:
            t_low = str(table.this.this).lower()
            if t_low in wanted:
                db_id = table.args.get("db")
                if not isinstance(db_id, sqlglot_exp.Identifier) or str(db_id.this).lower() not in wanted[t_low]:
                    raise refuse(t_low, taken.format(t_low))
                sel = _enclosing_select(table)
                sid = id(sel) if sel is not None else 0
                scope_counts = tables_by_select.setdefault(sid, {})
                scope_counts[t_low] = scope_counts.get(t_low, 0) + 1
                if scope_counts[t_low] > 1:
                    raise refuse(t_low, taken.format(t_low))

    for sid, scope_counts in tables_by_select.items():
        anc = select_parents.get(sid)
        while anc is not None:
            anc_counts = tables_by_select.get(anc)
            if anc_counts:
                for t_low in scope_counts:
                    if t_low in anc_counts:
                        raise refuse(t_low, taken.format(t_low))
            anc = select_parents.get(anc)


def _strip_mysql_column_dbs(sql: str, prefix: str = "") -> str:
    """Drop ``[catalog.]db.`` from every ``db.table.column`` in ``sql`` on
    sqlglot's MySQL AST; nothing else changes."""
    text = prefix + sql
    root = _ast_root(text, Dialect.MYSQL)
    edits: List[Tuple[int, int, str]] = []
    for column in root.find_all(sqlglot_exp.Column):
        db, tbl = column.args.get("db"), column.args.get("table")
        if isinstance(db, sqlglot_exp.Identifier) and isinstance(tbl, sqlglot_exp.Identifier):
            catalog = column.args.get("catalog")
            first = catalog if isinstance(catalog, sqlglot_exp.Identifier) else db
            edits.append(
                (
                    _located(text, first, len(prefix), Dialect.MYSQL)[0],
                    _located(text, tbl, len(prefix), Dialect.MYSQL)[0],
                    "",
                )
            )
    if not edits:
        return sql
    out = sql
    for start, end, new in sorted(edits, reverse=True):
        out = out[: start - len(prefix)] + new + out[end - len(prefix) :]
    return out


def strip_mysql_qualified_columns(view: ViewSpec) -> ViewSpec:
    """On MySQL/MariaDB, drop the database qualifier from ``db.table.column``
    references in ``view`` (and its parsed fragments) after verifying that no
    other FROM item, alias, CTE, or second table in the statement shares the
    table name. ``original_select_sql`` keeps the definition as written."""
    if not view.raw_select_sql:
        return view
    try:
        root = _ast_root(view.raw_select_sql, Dialect.MYSQL)
    except sqlglot.errors.SqlglotError:
        return view
    has_db_col = any(
        isinstance(c.args.get("db"), sqlglot_exp.Identifier)
        and isinstance(c.args.get("table"), sqlglot_exp.Identifier)
        for c in root.find_all(sqlglot_exp.Column)
    )
    if not has_db_col:
        return view
    try:
        _refuse_shadowed_mysql_qualified_columns(root)
        raw = _strip_mysql_column_dbs(view.raw_select_sql)
    except UnsupportedMaterializedViewError as exc:
        raise UnsupportedMaterializedViewError(f"View '{view.view_name}': {exc}") from exc
    except (sqlglot.errors.SqlglotError, ValueError) as exc:
        raise UnsupportedMaterializedViewError(
            f"View '{view.view_name}': database-qualified column references could not be rewritten safely ({exc}). "
            f"Give the table an alias in FROM and reference the alias instead."
        ) from exc

    def frag(text: Optional[str]) -> Optional[str]:
        if not text:
            return text
        try:
            return _strip_mysql_column_dbs(text, prefix="SELECT ")
        except (sqlglot.errors.SqlglotError, ValueError):
            return text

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
    "strip_mysql_qualified_columns",
    "view_relations",
)
