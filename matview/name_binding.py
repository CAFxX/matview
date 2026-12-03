"""How generated maintenance code is quoted and how it names relations.

Generated code runs later, in a writer's session. Neither the view text nor
that session may change what it does:

* every PostgreSQL body is dollar-quoted with a delimiter its text cannot contain
  (`pg_dollar_quote`);
* PostgreSQL functions run with a concrete ``search_path`` ending in ``pg_temp``
  (`pg_pinned_search_path`), and their reads of source tables are
  schema-qualified;
* MySQL and MariaDB resolve a name in a trigger to the writer session's
  ``TEMPORARY`` table, even when it is database-qualified, so every trigger
  first fails the write when a table it names is hidden by one
  (`guard_mysql_temporary_tables`). Reading through views instead, which would
  maintain such writes, changes plans: MySQL loses its single-row ``MIN``/``MAX``
  lookup, and MariaDB 11.8 returns wrong rows for a correlated ``HAVING``
  subquery.

Statements are read as sqlglot tokens, never with regular expressions.
"""

from __future__ import annotations

import string
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, List, Mapping, Optional, Sequence, Set, Tuple

from sqlglot.tokenizer_core import TokenType

from .sql_frontend import _command_free_tokenize, _tokenize_sql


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


@dataclass
class _Frame:
    """One parenthesis level of a statement."""

    from_list: bool = False  # a comma at this level starts another relation
    argument_from: bool = False  # EXTRACT(x FROM y) and friends
    cte: Optional[str] = None  # the plain-``WITH`` CTE this parenthesis defines
    shadowed: Set[str] = field(default_factory=set)  # CTE names visible here


_FUNCTIONS_WITH_FROM = frozenset({"EXTRACT", "TRIM", "SUBSTRING", "OVERLAY"})
_LIST_END = frozenset(
    {
        "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT",
        "SET", "SELECT", "VALUES", "WINDOW", "FOR", "RETURNING", "INTO", "THEN", "LOOP", "KEY",
        "DUPLICATE", "CONFLICT", "BEGIN", "DECLARE",
    }
)
# The first of these after a ``WITH`` list begins the statement that follows it.
_AFTER_WITH_LIST = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE"})
# ``UPDATE`` after these words is a clause, not a statement naming a table.
_UPDATE_CLAUSE_AFTER = frozenset({"KEY", "DO", "FOR", "ON", "AFTER", "BEFORE", "OR", "NO"})


def _is_word(tok: Any, sql: str) -> bool:
    """A bare or quoted identifier or keyword (not a literal, number or operator)."""
    if tok.token_type in (TokenType.STRING, TokenType.NUMBER, TokenType.HEREDOC_STRING, TokenType.NATIONAL_STRING):
        return False
    first = sql[tok.start]
    return first in '"`_' or first.isalpha() or not first.isascii()


def _keyword(tok: Any, sql: str) -> str:
    """The upper-cased (first) word of an unquoted token, else ``""``."""
    if tok is None or not _is_word(tok, sql) or sql[tok.start] in '"`':
        return ""
    # sqlglot reads some clauses (``GROUP BY``, ``ORDER BY``) as one token.
    return str(tok.text).upper().split()[0]


_ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _pg_identifier(tok: Any, sql: str) -> str:
    """The name PostgreSQL reads: quoted identifiers keep their case."""
    return str(tok.text) if sql[tok.start] == '"' else str(tok.text).translate(_ASCII_FOLD)


def qualify_pg_sources(sql: str, source_schemas: Mapping[str, str]) -> str:
    """``sql`` with every read of a table of ``source_schemas`` (``{table: schema}``)
    schema-qualified: references in relation position (``FROM``/``JOIN``/table
    lists, not column qualifiers, aliases or CTE references), including inside
    dollar-quoted function bodies, ``DO`` blocks and ``EXECUTE`` strings.
    """
    return _qualify(sql, tuple(sorted(source_schemas.items())))


# Cached: drift checks and repairs compile the same statements again, and
# tokenizing a join view's functions costs more than generating them.
@lru_cache(maxsize=1024)
def _qualify(sql: str, source_schemas: Tuple[Tuple[str, str], ...]) -> str:
    names = {table: '"' + schema.replace('"', '""') + '".' for table, schema in source_schemas}
    # PostgreSQL's own tokenizer reads dollar quotes: one pass per body.
    tokens = _command_free_tokenize(sql, "postgres")
    # A schema parsed from unquoted DDL may keep the case it was written in.
    cased = Counter(name.lower() for name in names)
    unfolded = {name.lower(): name for name in names if cased[name.lower()] == 1}
    edits: List[Tuple[int, int, str]] = []
    frames = [_Frame()]
    expect = False
    words = [_keyword(tok, sql) for tok in tokens]  # upper-cased keyword, or ""

    def word_at(i: int) -> str:
        return words[i] if 0 <= i < len(words) else ""

    def type_at(i: int) -> Any:
        return tokens[i].token_type if 0 <= i < len(tokens) else None

    def cte_defined_at(paren: int) -> Optional[str]:
        """The name, when ``tokens[paren]`` opens ``name [(cols)] AS (``."""
        i = paren - 1
        while word_at(i) in ("MATERIALIZED", "NOT"):
            i -= 1
        if word_at(i) != "AS":
            return None
        i -= 1
        if type_at(i) == TokenType.R_PAREN:
            while i >= 0 and type_at(i) != TokenType.L_PAREN:
                i -= 1
            i -= 1
        if i < 1 or not _is_word(tokens[i], sql):
            return None
        before = word_at(i - 1)
        if before not in ("WITH", "RECURSIVE") and type_at(i - 1) != TokenType.COMMA:
            return None
        return _pg_identifier(tokens[i], sql)

    def recursive_names(start: int) -> Set[str]:
        """Every name of the ``WITH RECURSIVE`` list following ``tokens[start]``:
        each is visible in the whole list, before its own definition too."""
        found: Set[str] = set()
        depth = 0
        for i in range(start + 1, len(tokens)):
            kind = type_at(i)
            if kind == TokenType.L_PAREN:
                name = cte_defined_at(i) if depth == 0 else None
                if name is not None:
                    found.add(name)
                depth += 1
            elif kind == TokenType.R_PAREN:
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (kind == TokenType.SEMICOLON or words[i] in _AFTER_WITH_LIST):
                break
        return found

    for i, tok in enumerate(tokens):
        kind = tok.token_type
        word = words[i]
        frame = frames[-1]
        if kind == TokenType.HEREDOC_STRING:
            if word_at(i - 1) in ("AS", "DO", "EXECUTE"):
                text = sql[tok.start : tok.end + 1]
                tag = text[1 : text.index("$", 1)]
                body = text[len(tag) + 2 : -(len(tag) + 2)]
                new_body = _qualify(body, source_schemas)
                if new_body != body:
                    edits.append((tok.start, tok.end + 1, pg_dollar_quote(new_body, tag)))
            expect = False
            continue
        if kind == TokenType.L_PAREN:
            argument_from = word_at(i - 1) in _FUNCTIONS_WITH_FROM
            frames.append(_Frame(from_list=expect, argument_from=argument_from, cte=cte_defined_at(i)))
            continue
        if kind == TokenType.R_PAREN:
            expect = False
            if len(frames) > 1:
                closed = frames.pop()
                if closed.cte is not None:
                    frames[-1].shadowed.add(closed.cte)
            continue
        if kind == TokenType.SEMICOLON:
            frames[-1] = _Frame()
            expect = False
            continue
        if kind == TokenType.COMMA:
            expect = frame.from_list
            continue
        if word == "WITH" and word_at(i + 1) != "ORDINALITY":
            # ``FROM (WITH ...`` opens a query, not a parenthesised table list.
            expect = frame.from_list = False
            if word_at(i + 1) == "RECURSIVE":
                frame.shadowed |= recursive_names(i + 1)
            continue
        if expect and word in ("ONLY", "LATERAL", "TABLE", "IGNORE", "LOW_PRIORITY"):
            continue
        if expect:
            expect = False
            ident = _pg_identifier(tok, sql) if _is_word(tok, sql) else ""
            name = ident if ident in names else None
            if name is None and sql[tok.start] != '"':
                name = unfolded.get(ident.lower())
            following = tokens[i + 1] if i + 1 < len(tokens) else None
            following_type = following.token_type if following is not None else None
            if (
                name is not None
                # A qualified or schema name, or a function call.
                and following_type not in (TokenType.DOT, TokenType.L_PAREN)
                and not any(ident in f.shadowed for f in frames)
            ):
                edits.append((tok.start, tok.start, names[name]))
            if word not in _LIST_END and word != "SELECT":
                continue
        if not word:
            continue
        if word == "FROM":
            distinct = word_at(i - 1) == "DISTINCT" and word_at(i - 2) in ("IS", "NOT")
            if not frame.argument_from and not distinct:
                expect = frame.from_list = True
        elif word in ("JOIN", "STRAIGHT_JOIN", "TRUNCATE"):
            expect = True
            frame.from_list = frame.from_list or word == "TRUNCATE"
        elif word == "LOCK" and word_at(i - 1) != "FOR":
            expect = frame.from_list = True
        elif word == "UPDATE" and word_at(i - 1) not in _UPDATE_CLAUSE_AFTER:
            expect = frame.from_list = True
        elif word == "USING":
            expect = i + 1 < len(tokens) and tokens[i + 1].token_type != TokenType.L_PAREN
        elif word in _LIST_END:
            frame.from_list = False

    out = sql
    for start, end, text in sorted(edits, reverse=True):
        out = out[:start] + text + out[end:]
    return out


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


def _mariadb_shadow_check(table: str) -> str:
    # MariaDB 11.2+ lists the session's temporary tables. ``DATABASE()`` is the
    # trigger's database, whatever the writer's current one is.
    literal = "'" + table.replace("\\", "\\\\").replace("'", "''") + "'"
    message = f"matview: a TEMPORARY table hides {table}"[:128].replace("\\", "\\\\").replace("'", "''")
    return (
        "IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
        f"AND TABLE_NAME = {literal} AND TABLE_TYPE = 'TEMPORARY') THEN "
        f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{message}'; END IF;"
    )


@lru_cache(maxsize=1024)
def _guard_trigger(ddl: str, relations: Tuple[str, ...], mariadb: bool) -> str:
    known = {name.lower(): name for name in relations}
    check = _mariadb_shadow_check if mariadb else _mysql_shadow_check
    tokens = _tokenize_sql(ddl, read="mysql", commands=False)
    begin = next((t for t in tokens if _keyword(t, ddl) == "BEGIN"), None)
    if begin is None:
        raise ValueError(f"MySQL trigger without a BEGIN block: {ddl[:80]!r}")
    words = {str(t.text).lower() for t in tokens if t.start > begin.end and _is_word(t, ddl)}
    checks = "".join(f"\n    {check(table)}" for table in sorted(known[w] for w in words if w in known))
    return ddl[: begin.end + 1] + checks + ddl[begin.end + 1 :]


def guard_mysql_temporary_tables(
    trigger_ddls: Sequence[str], relations: Sequence[str], *, mariadb: bool = False
) -> List[str]:
    """``trigger_ddls`` each starting with a check, per table of ``relations`` it
    names, that fails the write when a ``TEMPORARY`` table of the writer's
    session hides it. ``mariadb`` selects the MariaDB (11.2+) form."""
    named = tuple(sorted({name for name in relations if name}))
    return [_guard_trigger(ddl, named, mariadb) for ddl in trigger_ddls]


__all__: Tuple[str, ...] = (
    "guard_mysql_temporary_tables",
    "mysql_creates_temporary_table",
    "pg_dollar_quote",
    "pg_pinned_search_path",
    "pg_script_pin_statements",
    "qualify_pg_sources",
)
