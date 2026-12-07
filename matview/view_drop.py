"""Plan, and check the safety of, dropping one registered materialized view.

``MaterializedViewManager.drop_view()`` / ``planned_drop()`` use this module.
Every object is resolved in the schema that holds the matview catalog (the
registered schema: SQLite ``main``, the MySQL/MariaDB current database, the
PostgreSQL schema the catalog table resolves to) from the engine's own catalog,
and every DROP statement is qualified with that schema, so same-named objects
elsewhere on the search path (or TEMP objects on SQLite) are never touched.

Objects that would break after the drop are found from the engine's dependency
catalog where it has one (PostgreSQL ``pg_depend``) and otherwise by scanning
the definitions of views, triggers, routines and events with sqlglot's
tokenizer: a definition counts as a reader when any identifier token in it
names one of the view's relations or functions (string literals and command
arguments are scanned for embedded SQL, three levels deep), unless that
identifier is qualified with a different schema, or is unqualified in an
object of another MySQL/MariaDB database (it resolves there). Only objects a
matview catalog records are skipped, by exact name and kind (PostgreSQL
functions of another schema: when that schema's own catalog, if readable,
records them). The scan is lexical, hence conservative (an identically named
column also counts), and fails closed: a definition that cannot be
tokenized, is hidden from the current user, or is written in a procedural
language other than SQL/PL/pgSQL makes the drop refuse.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType

from .engines import Dialect, _sqlglot_dialect
from .sql_frontend import quote_sql_identifier

Execute = Callable[[Any, str, Sequence[Any]], Any]


class UnsafeDropError(RuntimeError):
    """Dropping a registered materialized view could drop or break objects it does not own.

    Raised by ``drop_view()`` / ``planned_drop()`` before any change (on
    PostgreSQL also from a rolled-back drop the server refused because of a
    dependency) when: a user view, rule, trigger, function, routine or event
    reads the view, one of its tables or functions; a user trigger is attached
    to one of its objects or uses one of its functions; an object recorded
    for it is also recorded for another registered view, or has an unexpected
    kind in the registered schema; a definition that could read it cannot be
    inspected; or the objects to drop differ from the ``expected_objects`` the
    caller reviewed.
    """


class DropObject(NamedTuple):
    """One step of ``drop_view()``: the object it drops and the exact statement.

    ``kind`` is ``view``, ``trigger``, ``function``, ``table`` or
    ``catalog entry``; ``sql`` is empty for the catalog entry (a
    parameterized ``DELETE`` of the view's row).
    """

    kind: str
    name: str
    sql: str


class DropPlan(NamedTuple):
    steps: List[DropObject]
    relations: List[str]  # the view's relations that exist in the registered schema
    functions: List[str]  # PostgreSQL: names of the view's functions that exist
    pg_relation_oids: List[int]
    pg_function_oids: List[int]
    pg_trigger_oids: List[int]


def _ident(name: str) -> sqlglot_exp.Identifier:
    return sqlglot_exp.to_identifier(name, quoted=True)


def _drop_sql(
    kind: str,
    name: str,
    dialect: Dialect,
    schema: Optional[str] = None,
    on: Optional[Tuple[str, str]] = None,
) -> str:
    table = sqlglot_exp.Table(this=_ident(name), db=_ident(schema) if schema else None)
    cluster = (
        sqlglot_exp.OnProperty(this=sqlglot_exp.Table(this=_ident(on[1]), db=_ident(on[0])))
        if on
        else None
    )
    node = sqlglot_exp.Drop(tables=[table], kind=kind, exists=True, cluster=cluster)
    return node.sql(dialect=_sqlglot_dialect(dialect)) + ";"


def created_name(name: str, dialect: Dialect) -> str:
    """The name the engine gives the object matview generated for the recorded ``name``.

    Generated DDL leaves simple identifiers unquoted (and quotes the rest), and
    PostgreSQL folds unquoted identifiers to lower case, so a view recorded as
    ``SalesSummary`` is the relation ``salessummary`` there.
    """
    if dialect == Dialect.POSTGRES and quote_sql_identifier(name, dialect, allow_qualified=False) == name:
        return name.lower()
    return name


def effective_entry(entry: Dict[str, Any], dialect: Dialect) -> Dict[str, Any]:
    """``entry`` with every recorded object name mapped through ``created_name``."""
    out = dict(entry)
    out["backing_table"] = created_name(entry["backing_table"], dialect)
    for key in ("aux_tables", "trigger_names"):
        out[key] = [created_name(n, dialect) for n in entry[key]]
    out["function_names"] = [
        created_name(str(fn).partition("(")[0], dialect) + (("(" + str(fn).partition("(")[2]) if "(" in str(fn) else "")
        for fn in entry["function_names"]
    ]
    return out


class NameRules:
    """How the engine compares identifiers (as written in SQL) with stored names."""

    def __init__(self, dialect: Dialect, mysql_case_sensitive: bool = True) -> None:
        self.dialect = dialect
        self.mysql_case_sensitive = mysql_case_sensitive

    def stored(self, name: str) -> str:
        """Normalize a stored object name (catalog/information_schema spelling)."""
        if self.dialect == Dialect.POSTGRES:
            return name
        if self.dialect == Dialect.MYSQL and self.mysql_case_sensitive:
            return name
        return name.lower()

    def written(self, text: str, quoted: bool) -> str:
        """Normalize an identifier as written in a definition."""
        if self.dialect == Dialect.POSTGRES:
            return text if quoted else text.lower()
        return self.stored(text)

    def same(self, a: str, b: str) -> bool:
        return self.stored(a) == self.stored(b)


def _is_string(tok: Any) -> bool:
    return tok.token_type.name.endswith("STRING")


def _identifier_like(tok: Any) -> bool:
    return not _is_string(tok) and tok.token_type not in (
        TokenType.NUMBER,
        TokenType.DOT,
        TokenType.L_PAREN,
        TokenType.R_PAREN,
        TokenType.COMMA,
        TokenType.SEMICOLON,
    )


def _tokenize_mysql_with_mode(sql: str, sql_mode: str = "") -> List[Tuple[str, str, bool]]:
    """Tokenize MySQL/MariaDB SQL according to its exact ``sql_mode``.

    Returns ``(kind, text, quoted)`` triples where ``kind`` is ``"IDENT"``,
    ``"STRING"``, ``"DOT"``, or ``"PUNCT"``. Respects ``ANSI_QUOTES`` / ``ANSI``
    (double-quoted identifiers) and ``NO_BACKSLASH_ESCAPES`` (disables backslash
    escapes inside string literals), unwraps executable comments
    (``/*! ... */`` and ``/*M! ... */``) so their bodies are scanned, and raises
    ``sqlglot.errors.TokenError`` on unterminated quotes or comments.
    """
    modes = {m.strip().upper() for m in (sql_mode or "").split(",") if m.strip()}
    ansi_quotes = "ANSI_QUOTES" in modes or "ANSI" in modes
    no_backslash = "NO_BACKSLASH_ESCAPES" in modes
    tokens: List[Tuple[str, str, bool]] = []
    n = len(sql)
    i = 0
    exec_comment_depth = 0

    def _read_quoted_ident(quote_ch: str, start: int) -> Tuple[str, int]:
        buf: List[str] = []
        j = start + 1
        while j < n:
            ch = sql[j]
            if ch == quote_ch:
                if j + 1 < n and sql[j + 1] == quote_ch:
                    buf.append(quote_ch)
                    j += 2
                    continue
                return "".join(buf), j + 1
            buf.append(ch)
            j += 1
        raise sqlglot.errors.TokenError(f"Unterminated quoted identifier in MySQL definition at offset {start}")

    def _read_string(quote_ch: str, start: int) -> Tuple[str, int]:
        buf: List[str] = []
        j = start + 1
        while j < n:
            ch = sql[j]
            if not no_backslash and ch == "\\":
                if j + 1 >= n:
                    raise sqlglot.errors.TokenError(f"Unterminated escape in MySQL string at offset {j}")
                nxt = sql[j + 1]
                esc_map = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "b": "\b"}
                buf.append(esc_map.get(nxt, nxt))
                j += 2
                continue
            if ch == quote_ch:
                if j + 1 < n and sql[j + 1] == quote_ch:
                    buf.append(quote_ch)
                    j += 2
                    continue
                return "".join(buf), j + 1
            buf.append(ch)
            j += 1
        raise sqlglot.errors.TokenError(f"Unterminated string literal in MySQL definition at offset {start}")

    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "#":
            i += 1
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-" and (i + 2 == n or sql[i + 2].isspace() or ord(sql[i + 2]) < 32):
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if ch == "*" and exec_comment_depth > 0 and i + 1 < n and sql[i + 1] == "/":
            exec_comment_depth -= 1
            i += 2
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            if i + 2 < n and sql[i + 2] == "!":
                i += 3
                digits = 0
                while i < n and digits < 5 and "0" <= sql[i] <= "9":
                    i += 1
                    digits += 1
                exec_comment_depth += 1
                continue
            if i + 3 < n and sql[i + 2] in ("M", "m") and sql[i + 3] == "!":
                i += 4
                digits = 0
                while i < n and digits < 6 and "0" <= sql[i] <= "9":
                    i += 1
                    digits += 1
                exec_comment_depth += 1
                continue
            end = i + 2
            while end + 1 < n and not (sql[end] == "*" and sql[end + 1] == "/"):
                end += 1
            if end + 1 >= n:
                raise sqlglot.errors.TokenError(f"Unterminated block comment in MySQL definition at offset {i}")
            i = end + 2
            continue
        if ch == "`":
            ident, i = _read_quoted_ident("`", i)
            tokens.append(("IDENT", ident, True))
            continue
        if ch == '"':
            if ansi_quotes:
                ident, i = _read_quoted_ident('"', i)
                tokens.append(("IDENT", ident, True))
            else:
                text, i = _read_string('"', i)
                tokens.append(("STRING", text, False))
            continue
        if ch == "'":
            text, i = _read_string("'", i)
            tokens.append(("STRING", text, False))
            continue
        if ch == ".":
            tokens.append(("DOT", ".", False))
            i += 1
            continue
        if ch.isalpha() or ch in ("_", "$") or ord(ch) >= 0x80:
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in ("_", "$") or ord(sql[j]) >= 0x80):
                j += 1
            tokens.append(("IDENT", sql[i:j], False))
            i = j
            continue
        if "0" <= ch <= "9":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in ("_", "$") or ord(sql[j]) >= 0x80):
                j += 1
            word = sql[i:j]
            tokens.append(("PUNCT" if all("0" <= c <= "9" for c in word) else "IDENT", word, False))
            i = j
            continue
        tokens.append(("PUNCT", ch, False))
        i += 1
    if exec_comment_depth > 0:
        raise sqlglot.errors.TokenError("Unterminated executable comment in MySQL definition")
    return tokens


def _mysql_mentions(
    sql: str,
    targets: Set[str],
    schema: str,
    rules: NameRules,
    *,
    sql_mode: str = "",
    declared_name: Optional[str] = None,
    qualified_only: bool = False,
    _depth: int = 0,
) -> bool:
    """MySQL/MariaDB-specific ``mentions()`` using ``_tokenize_mysql_with_mode``."""
    tokens = _tokenize_mysql_with_mode(sql, sql_mode)
    own_schema = rules.stored(schema)
    pending_declared = rules.stored(declared_name) if declared_name else None
    i = 0
    ntoks = len(tokens)
    while i < ntoks:
        kind, text, quoted = tokens[i]
        # Skip SHOW CREATE's DEFINER = `user`@`host` clause so usernames/hosts
        # never falsely match targets or prematurely consume pending_declared.
        if (
            kind == "IDENT"
            and not quoted
            and text.upper() == "DEFINER"
            and i + 2 < ntoks
            and tokens[i + 1] == ("PUNCT", "=", False)
        ):
            i += 3  # skip DEFINER = <user>
            if i + 1 < ntoks and tokens[i] == ("PUNCT", "@", False):
                i += 2  # skip @ <host>
            continue
        if pending_declared is not None and kind == "IDENT":
            if rules.written(text, quoted) == pending_declared:
                pending_declared = None
                i += 1
                continue
        if kind == "STRING":
            if _depth < 3 and text:
                try:
                    if _mysql_mentions(
                        text,
                        targets,
                        schema,
                        rules,
                        sql_mode=sql_mode,
                        declared_name=None,
                        qualified_only=qualified_only,
                        _depth=_depth + 1,
                    ):
                        return True
                except sqlglot.errors.TokenError:
                    pass
            i += 1
            continue
        if kind != "IDENT":
            i += 1
            continue
        if rules.written(text, quoted) not in targets:
            i += 1
            continue
        if i >= 2 and tokens[i - 1][0] == "DOT" and tokens[i - 2][0] == "IDENT":
            qualifier = rules.written(tokens[i - 2][1], tokens[i - 2][2])
            if qualifier != own_schema:
                i += 1
                continue
        elif qualified_only:
            i += 1
            continue
        return True
    return False


def _mysql_global_privileges(cur: Any, session_sql_mode: str = "") -> Optional[Set[str]]:
    """Return global (``*.*``) privileges for ``CURRENT_USER()`` (including active
    roles when available) from ``SHOW GRANTS``.

    Returns ``None`` if grants cannot be read or parsed (fail closed).
    """
    grant_stmts: List[str] = []
    try:
        cur.execute("SHOW GRANTS FOR CURRENT_USER()")
        rows = cur.fetchall()
    except Exception:
        return None
    if not rows:
        return None
    grant_stmts.extend(str(r[0] or "") for r in rows)
    # Also expand active roles if CURRENT_ROLE() is supported and non-empty.
    try:
        cur.execute("SELECT CURRENT_ROLE()")
        role_row = cur.fetchone()
        role_str = str(role_row[0] or "").strip() if role_row and role_row[0] is not None else ""
    except Exception:
        role_str = ""
    if role_str and role_str.upper() != "NONE":
        try:
            cur.execute(f"SHOW GRANTS FOR CURRENT_USER() USING {role_str}")
            grant_stmts.extend(str(r[0] or "") for r in cur.fetchall())
        except Exception:
            # MariaDB uses SHOW GRANTS FOR <role> rather than USING <role>.
            try:
                cur.execute(f"SHOW GRANTS FOR {role_str}")
                grant_stmts.extend(str(r[0] or "") for r in cur.fetchall())
            except Exception:
                pass
    privs: Set[str] = set()
    for stmt in grant_stmts:
        try:
            toks = _tokenize_mysql_with_mode(stmt, session_sql_mode)
        except sqlglot.errors.TokenError:
            return None
        # Match: GRANT <priv1>, <priv2>, ... ON *.* TO ...
        if not toks or toks[0][0] != "IDENT" or toks[0][1].upper() != "GRANT":
            continue
        on_idx: Optional[int] = None
        for idx in range(1, len(toks)):
            if toks[idx][0] == "IDENT" and toks[idx][1].upper() == "ON":
                on_idx = idx
                break
        if on_idx is None or on_idx + 3 >= len(toks):
            continue
        if (
            toks[on_idx + 1] == ("PUNCT", "*", False)
            and toks[on_idx + 2] == ("DOT", ".", False)
            and toks[on_idx + 3] == ("PUNCT", "*", False)
        ):
            cur_words: List[str] = []
            for kind, text, _ in toks[1:on_idx]:
                if kind == "PUNCT" and text == ",":
                    if cur_words:
                        privs.add(" ".join(cur_words))
                        cur_words = []
                elif kind == "IDENT":
                    cur_words.append(text.upper())
            if cur_words:
                privs.add(" ".join(cur_words))
    return privs


def mentions(
    sql: str,
    targets: Set[str],
    schema: str,
    rules: NameRules,
    declared_name: Optional[str] = None,
    qualified_only: bool = False,
    _depth: int = 0,
    sql_mode: str = "",
) -> bool:
    """Whether any identifier in ``sql`` names one of ``targets`` (normalized with ``rules.stored``).

    An identifier qualified with a schema other than ``schema`` does not count,
    nor, with ``qualified_only`` (the definition's unqualified names resolve
    in another schema), does an unqualified one, nor the first occurrence of
    ``declared_name`` (the name a ``CREATE`` statement declares). Raises
    sqlglot.errors.TokenError when ``sql`` cannot be tokenized.
    """
    if rules.dialect == Dialect.MYSQL:
        return _mysql_mentions(
            sql,
            targets,
            schema,
            rules,
            sql_mode=sql_mode,
            declared_name=declared_name,
            qualified_only=qualified_only,
            _depth=_depth,
        )
    tokens = sqlglot.tokenize(sql, read=_sqlglot_dialect(rules.dialect))
    own_schema = rules.stored(schema)
    pending_declared = rules.stored(declared_name) if declared_name else None
    for i, tok in enumerate(tokens):
        if pending_declared is not None and _identifier_like(tok) and not _is_string(tok):
            if rules.written(tok.text, tok.token_type == TokenType.IDENTIFIER) == pending_declared:
                pending_declared = None
                continue
        if _is_string(tok):
            # Command arguments and literals may hold SQL (dynamic SQL, PL/pgSQL
            # statements the SQL tokenizer reads as COMMAND + STRING): scan them too.
            if _depth < 3 and tok.text:
                try:
                    if mentions(tok.text, targets, schema, rules, None, qualified_only, _depth + 1):
                        return True
                except sqlglot.errors.TokenError:
                    pass
            continue
        if not _identifier_like(tok):
            continue
        if rules.written(tok.text, tok.token_type == TokenType.IDENTIFIER) not in targets:
            continue
        if i >= 2 and tokens[i - 1].token_type == TokenType.DOT and _identifier_like(tokens[i - 2]):
            qualifier = rules.written(tokens[i - 2].text, tokens[i - 2].token_type == TokenType.IDENTIFIER)
            if qualifier != own_schema:
                continue
        elif qualified_only:
            continue
        return True
    return False


def registered_schema(cur: Any, execute: Execute, dialect: Dialect, catalog_table: str) -> str:
    if dialect == Dialect.SQLITE:
        return "main"
    if dialect == Dialect.MYSQL:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        if not row or row[0] is None:
            raise RuntimeError("no current database is selected")
        return str(row[0])
    execute(
        cur,
        "SELECT n.nspname FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.oid = pg_catalog.to_regclass(pg_catalog.quote_ident(?))",
        (catalog_table,),
    )
    row = cur.fetchone()
    if not row:
        raise RuntimeError(f"the materialized-view catalog {catalog_table} could not be read")
    return str(row[0])


def mysql_names_case_sensitive(cur: Any) -> bool:
    cur.execute("SELECT @@lower_case_table_names")
    row = cur.fetchone()
    return bool(row) and int(row[0]) == 0


def _relation_roles(view: str, entry: Dict[str, Any]) -> List[Tuple[str, str]]:
    return [(view, "view")] + [(t, "table") for t in [entry["backing_table"], *entry["aux_tables"]]]


def _kind_mismatch(schema: str, name: str, role: str, actual: str) -> UnsafeDropError:
    return UnsafeDropError(
        f"Refusing to drop: {schema}.{name} is recorded as the materialized view's {role} but is a "
        f"{actual} in the registered schema. Nothing was changed."
    )


def _user_trigger_error(view: str, trigger: str, on: str, why: str) -> UnsafeDropError:
    return UnsafeDropError(
        f"Refusing to drop materialized view '{view}': user trigger {trigger} on {on} {why}; "
        f"drop it first. Nothing was changed."
    )


def plan_sqlite(cur: Any, view: str, entry: Dict[str, Any], rules: NameRules) -> DropPlan:
    cur.execute("SELECT type, name, tbl_name FROM main.sqlite_master WHERE type IN ('table', 'view', 'trigger')")
    rows = [(str(t), str(n), str(tbl)) for t, n, tbl in cur.fetchall()]
    by_name = {rules.stored(n): (t, n) for t, n, _ in rows if t in ("table", "view")}
    steps: List[DropObject] = []
    relations: List[str] = []
    for name, role in _relation_roles(view, entry):
        found = by_name.get(rules.stored(name))
        if found is None:
            continue
        if found[0] != role:
            raise _kind_mismatch("main", name, role, found[0])
        relations.append(found[1])
    owned = {rules.stored(r) for r in relations}
    recorded = {rules.stored(t) for t in entry["trigger_names"]}
    triggers: List[str] = []
    for t, n, tbl in rows:
        if t != "trigger":
            continue
        if rules.stored(n) in recorded:
            triggers.append(n)
        elif rules.stored(tbl) in owned:
            raise _user_trigger_error(view, n, tbl, "is attached to it and would be dropped with it")
    if relations and rules.same(relations[0], view):
        steps.append(DropObject("view", relations[0], _drop_sql("VIEW", relations[0], Dialect.SQLITE, "main")))
    steps += [DropObject("trigger", t, _drop_sql("TRIGGER", t, Dialect.SQLITE, "main")) for t in triggers]
    steps += [
        DropObject("table", r, _drop_sql("TABLE", r, Dialect.SQLITE, "main"))
        for r in relations
        if not rules.same(r, view)
    ]
    return DropPlan(steps, relations, [], [], [], [])


def plan_mysql(cur: Any, execute: Execute, schema: str, view: str, entry: Dict[str, Any], rules: NameRules) -> DropPlan:
    execute(cur, "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA = ?", (schema,))
    by_name = {rules.stored(str(n)): (str(n), "view" if str(t).upper() == "VIEW" else "table") for n, t in cur.fetchall()}
    relations: List[str] = []
    for name, role in _relation_roles(view, entry):
        found = by_name.get(rules.stored(name))
        if found is None:
            continue
        if found[1] != role:
            raise _kind_mismatch(schema, name, role, found[1])
        relations.append(found[0])
    owned = {rules.stored(r) for r in relations}
    recorded = {rules.stored(t) for t in entry["trigger_names"]}
    execute(cur, "SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = ?", (schema,))
    triggers: List[str] = []
    for n, tbl in cur.fetchall():
        if rules.stored(str(n)) in recorded:
            triggers.append(str(n))
        elif rules.stored(str(tbl)) in owned:
            raise _user_trigger_error(view, str(n), str(tbl), "is attached to it and would be dropped with it")
    steps: List[DropObject] = []
    if relations and rules.same(relations[0], view):
        steps.append(DropObject("view", relations[0], _drop_sql("VIEW", relations[0], Dialect.MYSQL, schema)))
    steps += [DropObject("trigger", t, _drop_sql("TRIGGER", t, Dialect.MYSQL, schema)) for t in triggers]
    steps += [
        DropObject("table", r, _drop_sql("TABLE", r, Dialect.MYSQL, schema)) for r in relations if not rules.same(r, view)
    ]
    return DropPlan(steps, relations, [], [], [], [])


def plan_postgres(cur: Any, execute: Execute, schema: str, view: str, entry: Dict[str, Any]) -> DropPlan:
    roles = _relation_roles(view, entry)
    execute(
        cur,
        "SELECT c.oid, c.relname, c.relkind FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ? AND c.relname::text = ANY(?::text[])",
        (schema, [n for n, _ in roles]),
    )
    found = {str(name): (int(oid), str(kind)) for oid, name, kind in cur.fetchall()}
    relations: List[str] = []
    rel_oids: List[int] = []
    for name, role in roles:
        if name not in found:
            continue
        oid, kind = found[name]
        if (role == "view") != (kind == "v") or kind not in ("v", "r", "p"):
            raise _kind_mismatch(schema, name, role, {"v": "view", "r": "table", "p": "table"}.get(kind, f"relkind {kind}"))
        relations.append(name)
        rel_oids.append(oid)

    functions: List[Tuple[int, str, str]] = []  # (oid, name, DROP statement)
    for fn in entry["function_names"]:
        signature = fn if "(" in fn else fn + "()"
        execute(
            cur,
            "SELECT p.oid, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid) "
            "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = ? AND p.oid = pg_catalog.to_regprocedure(pg_catalog.quote_ident(?) || '.' || ?)",
            (schema, schema, signature),
        )
        row = cur.fetchone()
        if row:
            qualified = (
                f"{quote_sql_identifier(schema, Dialect.POSTGRES, force=True)}."
                f"{quote_sql_identifier(str(row[1]), Dialect.POSTGRES, force=True)}({row[2]})"
            )
            functions.append((int(row[0]), str(row[1]), f"DROP FUNCTION {qualified};"))
    fn_oids = [f[0] for f in functions]

    # Every trigger on the view's relations, using its functions, or carrying a
    # recorded name. Partition clones (they depend on their parent trigger) go
    # with the parent.
    recorded = set(entry["trigger_names"])
    execute(
        cur,
        "SELECT t.oid, t.tgname, t.tgfoid, t.tgrelid, n.nspname, c.relname, "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_catalog.pg_trigger'::pg_catalog.regclass "
        "AND d.objid = t.oid AND d.refclassid = 'pg_catalog.pg_trigger'::pg_catalog.regclass) "
        "FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE NOT t.tgisinternal AND (t.tgrelid = ANY(?::pg_catalog.oid[]) "
        "OR t.tgfoid = ANY(?::pg_catalog.oid[]) OR t.tgname::text = ANY(?::text[])) "
        "ORDER BY n.nspname, c.relname, t.tgname",
        (rel_oids, fn_oids, sorted(recorded)),
    )
    rows = [(int(o), str(tg), int(fo), int(rel), str(ns), str(rn), bool(clone)) for o, tg, fo, rel, ns, rn, clone in cur.fetchall()]
    ours_rel = set(rel_oids)
    ours_fn = set(fn_oids)
    tables_with_our_triggers = {rel for _, _, fo, rel, _, _, _ in rows if fo in ours_fn}
    trigger_oids: List[int] = []
    trigger_steps: List[DropObject] = []
    for oid, tg, fo, rel, ns, rn, clone in rows:
        where = f"{ns}.{rn}"
        if rel in ours_rel:
            if tg not in recorded:
                raise _user_trigger_error(view, tg, where, "is attached to it and would be dropped with it")
            trigger_oids.append(oid)  # dropped with its relation
            continue
        if fo in ours_fn and tg not in recorded:
            raise _user_trigger_error(view, tg, where, "uses one of its maintenance functions")
        if tg in recorded and (fo in ours_fn or rel in tables_with_our_triggers):
            trigger_oids.append(oid)
            if not clone:
                trigger_steps.append(
                    DropObject("trigger", f"{tg} ON {where}", _drop_sql("TRIGGER", tg, Dialect.POSTGRES, on=(ns, rn)))
                )

    steps: List[DropObject] = list(trigger_steps)
    if relations and relations[0] == view:
        steps.append(DropObject("view", f"{schema}.{view}", _drop_sql("VIEW", view, Dialect.POSTGRES, schema)))
    steps += [DropObject("function", f"{schema}.{name}", sql) for _, name, sql in functions]
    steps += [
        DropObject("table", f"{schema}.{r}", _drop_sql("TABLE", r, Dialect.POSTGRES, schema)) for r in relations if r != view
    ]
    return DropPlan(steps, relations, [f[1] for f in functions], rel_oids, fn_oids, trigger_oids)


def _targets(plan: DropPlan, rules: NameRules) -> Set[str]:
    return {rules.stored(n) for n in [*plan.relations, *plan.functions]}


def _recorded(catalog: Dict[str, Dict[str, Any]], kind: str, rules: NameRules) -> Set[str]:
    """Names of ``kind`` (view, trigger, function) that the catalog records, in its schema."""
    names: Set[str] = set()
    for view_name, entry in catalog.items():
        if kind == "view":
            names.add(view_name)
        elif kind == "trigger":
            names.update(entry["trigger_names"])
        else:
            names.update(str(fn).split("(", 1)[0] for fn in entry["function_names"])
    return {rules.stored(n) for n in names}


def dependents_sqlite(cur: Any, plan: DropPlan, catalog: Dict[str, Dict[str, Any]], rules: NameRules) -> List[str]:
    targets = _targets(plan, rules)
    recorded = {"view": _recorded(catalog, "view", rules), "trigger": _recorded(catalog, "trigger", rules)}
    found: List[str] = []
    for schema in ("main", "temp"):
        master = "main.sqlite_master" if schema == "main" else "sqlite_temp_master"
        cur.execute(f"SELECT type, name, sql FROM {master} WHERE type IN ('view', 'trigger') ORDER BY type, name")
        for kind, name, sql in cur.fetchall():
            kind_s, name_s = str(kind), str(name)
            if schema == "main" and rules.stored(name_s) in recorded[kind_s]:
                continue  # matview's own (this catalog records it)
            label = f"{kind_s} {schema}.{name_s}"
            try:
                if mentions(str(sql or ""), targets, "main", rules, declared_name=name_s):
                    found.append(label)
            except sqlglot.errors.TokenError:
                found.append(f"{label} (definition could not be analyzed)")
    return found


_MYSQL_NOT_FOUND_ERRNOS: frozenset[int] = frozenset({
    1049,  # ER_BAD_DB_ERROR (Unknown database)
    1146,  # ER_NO_SUCH_TABLE (Table/view doesn't exist)
    1305,  # ER_SP_DOES_NOT_EXIST (PROCEDURE/FUNCTION does not exist)
    1360,  # ER_TRG_DOES_NOT_EXIST (Trigger does not exist)
    1539,  # ER_EVENT_DOES_NOT_EXIST (Unknown event)
})


def _is_mysql_not_found_error(exc: Exception) -> bool:
    """True only when a MySQL/MariaDB driver reports that the target object or
    its database was concurrently dropped between enumeration and SHOW CREATE."""
    errno = getattr(exc, "errno", None)
    if isinstance(errno, int):
        return errno in _MYSQL_NOT_FOUND_ERRNOS
    if exc.args and isinstance(exc.args[0], int):
        return exc.args[0] in _MYSQL_NOT_FOUND_ERRNOS
    return False


def _mysql_qual(schema_name: str, obj_name: str) -> str:
    return (
        f"{_ident(schema_name).sql(dialect='mysql')}."
        f"{_ident(obj_name).sql(dialect='mysql')}"
    )


def dependents_mysql(
    cur: Any, schema: str, plan: DropPlan, catalog: Dict[str, Dict[str, Any]], rules: NameRules
) -> List[str]:
    targets = _targets(plan, rules)
    recorded = {"view": _recorded(catalog, "view", rules), "trigger": _recorded(catalog, "trigger", rules)}
    found: List[str] = []

    try:
        cur.execute("SELECT @@sql_mode")
        sm_row = cur.fetchone()
        session_sql_mode = str(sm_row[0] or "") if sm_row else ""
    except Exception:
        found.append("session sql_mode could not be read (view definitions may be hidden or mis-tokenized)")
        session_sql_mode = ""

    # Verify the current user can enumerate all views, triggers, routines, and
    # events across every database; without global visibility privileges,
    # information_schema silently omits other databases' objects.
    global_privs = _mysql_global_privileges(cur, session_sql_mode)
    if global_privs is None:
        found.append("other databases' objects may be hidden from this user (could not verify global privileges)")
    else:
        has_all = "ALL PRIVILEGES" in global_privs or "ALL" in global_privs
        if not (has_all or "SHOW VIEW" in global_privs):
            found.append("other databases' views may be hidden from this user (missing global SHOW VIEW privilege)")
        if not (has_all or "TRIGGER" in global_privs):
            found.append("other databases' triggers may be hidden from this user (missing global TRIGGER privilege)")
        if not (has_all or "EVENT" in global_privs):
            found.append("other databases' events may be hidden from this user (missing global EVENT privilege)")
        if not (
            has_all
            or "SHOW_ROUTINE" in global_privs
            or "SHOW ROUTINE" in global_privs
            or "SHOW CREATE ROUTINE" in global_privs
            or "SELECT" in global_privs
            or "ALTER ROUTINE" in global_privs
            or "CREATE ROUTINE" in global_privs
        ):
            found.append("other databases' routines may be hidden from this user (missing global SHOW_ROUTINE/SELECT privilege)")

    system = "('mysql', 'sys', 'information_schema', 'performance_schema')"

    def _check_definition(
        label: str,
        definition: Optional[str],
        sql_mode: str,
        declared_name: str,
        qualified_only: bool,
    ) -> None:
        if not definition:
            found.append(f"{label} (its definition is hidden from this user)")
            return
        try:
            if _mysql_mentions(
                definition,
                targets,
                schema,
                rules,
                sql_mode=sql_mode,
                declared_name=declared_name,
                qualified_only=qualified_only,
            ):
                found.append(label)
        except sqlglot.errors.TokenError:
            found.append(f"{label} (definition could not be analyzed)")

    # 1. Views: SHOW CREATE VIEW avoids information_schema truncation/garbling.
    # On MySQL, SHOW CREATE VIEW omits the qualifier for tables in the caller's
    # current database (which is ``schema``), while qualifying tables in other
    # databases (including ``obj_schema``), so unqualified names resolve in
    # ``schema`` and ``qualified_only`` must be False.
    try:
        cur.execute(
            f"SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEWS "
            f"WHERE TABLE_SCHEMA NOT IN {system} ORDER BY 1, 2"
        )
        view_rows = cur.fetchall()
    except Exception:
        found.append("views could not be enumerated (information_schema.VIEWS unreadable)")
        view_rows = ()
    for obj_schema, name in view_rows:
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        if here and rules.stored(name_s) in recorded["view"]:
            continue
        label = f"view {obj_schema_s}.{name_s}"
        try:
            cur.execute(f"SHOW CREATE VIEW {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            definition = str(row[1]) if row and len(row) > 1 and row[1] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _check_definition(label, definition, session_sql_mode, name_s, qualified_only=False)

    # 2. Triggers: SHOW CREATE TRIGGER preserves backtick-containing identifiers
    # that MySQL 8.4/9.x garble in information_schema.TRIGGERS.ACTION_STATEMENT,
    # and reports the trigger's exact sql_mode.
    try:
        cur.execute(
            f"SELECT TRIGGER_SCHEMA, TRIGGER_NAME FROM information_schema.TRIGGERS "
            f"WHERE TRIGGER_SCHEMA NOT IN {system} ORDER BY 1, 2"
        )
        trigger_rows = cur.fetchall()
    except Exception:
        found.append("triggers could not be enumerated (information_schema.TRIGGERS unreadable)")
        trigger_rows = ()
    for obj_schema, name in trigger_rows:
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        if here and rules.stored(name_s) in recorded["trigger"]:
            continue
        label = f"trigger {obj_schema_s}.{name_s}"
        try:
            cur.execute(f"SHOW CREATE TRIGGER {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            trg_mode = str(row[1] or "") if row and len(row) > 1 else ""
            definition = str(row[2]) if row and len(row) > 2 and row[2] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _check_definition(label, definition, trg_mode, name_s, qualified_only=not here)

    # 3. Routines (procedures & functions): SHOW CREATE PROCEDURE/FUNCTION.
    try:
        cur.execute(
            f"SELECT ROUTINE_SCHEMA, ROUTINE_NAME, ROUTINE_TYPE FROM information_schema.ROUTINES "
            f"WHERE ROUTINE_SCHEMA NOT IN {system} ORDER BY 1, 2, 3"
        )
        routine_rows = cur.fetchall()
    except Exception:
        found.append("routines could not be enumerated (information_schema.ROUTINES unreadable)")
        routine_rows = ()
    for obj_schema, name, rtype in routine_rows:
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        label = f"routine {obj_schema_s}.{name_s}"
        rtype_u = str(rtype or "").upper()
        if rtype_u not in ("PROCEDURE", "FUNCTION"):
            found.append(f"{label} (unknown routine type {rtype_u!r})")
            continue
        try:
            cur.execute(f"SHOW CREATE {rtype_u} {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            r_mode = str(row[1] or "") if row and len(row) > 1 else ""
            definition = str(row[2]) if row and len(row) > 2 and row[2] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _check_definition(label, definition, r_mode, name_s, qualified_only=not here)

    # 4. Events: SHOW CREATE EVENT.
    try:
        cur.execute(
            f"SELECT EVENT_SCHEMA, EVENT_NAME FROM information_schema.EVENTS "
            f"WHERE EVENT_SCHEMA NOT IN {system} ORDER BY 1, 2"
        )
        event_rows = cur.fetchall()
    except Exception:
        found.append("events could not be enumerated (information_schema.EVENTS unreadable)")
        event_rows = ()
    for obj_schema, name in event_rows:
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        label = f"event {obj_schema_s}.{name_s}"
        try:
            cur.execute(f"SHOW CREATE EVENT {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            ev_mode = str(row[1] or "") if row and len(row) > 1 else ""
            definition = str(row[3]) if row and len(row) > 3 and row[3] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _check_definition(label, definition, ev_mode, name_s, qualified_only=not here)

    return found


def _function_signatures(function_names: Sequence[Any]) -> Set[Tuple[str, str]]:
    """(name, argument types without blanks) of recorded functions (``fn`` or ``fn(types)``)."""
    out: Set[Tuple[str, str]] = set()
    for fn in function_names:
        name, _, args = str(fn).partition("(")
        out.add((created_name(name, Dialect.POSTGRES), "".join(args.rstrip(")").split())))
    return out


def _schema_catalog_functions(cur: Any, execute: Execute, schema: str, catalog_table: str) -> Optional[Set[Tuple[str, str]]]:
    """Function signatures recorded by the matview catalog in ``schema``; None when it has none or it is unreadable."""
    execute(
        cur,
        "SELECT c.oid FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ? AND c.relname = ? AND c.relkind IN ('r', 'p') "
        "AND pg_catalog.has_table_privilege(c.oid, 'SELECT')",
        (schema, catalog_table),
    )
    if not cur.fetchall():
        return None
    qualified = (
        f"{quote_sql_identifier(schema, Dialect.POSTGRES, force=True)}."
        f"{quote_sql_identifier(catalog_table, Dialect.POSTGRES, force=True)}"
    )
    cur.execute(f"SELECT function_names_json FROM {qualified}")
    names: List[Any] = []
    for (raw,) in cur.fetchall():
        try:
            names.extend(json.loads(raw) if isinstance(raw, str) else raw or [])
        except (TypeError, ValueError):
            return None
    return _function_signatures(names)


def dependents_postgres(
    cur: Any,
    execute: Execute,
    schema: str,
    plan: DropPlan,
    catalog: Dict[str, Dict[str, Any]],
    catalog_table: str,
    rules: NameRules,
) -> List[str]:
    found: List[str] = []
    rel_oids, fn_oids, trg_oids = plan.pg_relation_oids, plan.pg_function_oids, plan.pg_trigger_oids
    # Objects the server records as depending on the view's relations or
    # functions (views, materialized views, rules, SQL-standard function
    # bodies, foreign keys, defaults, ...), other than the view's own.
    execute(
        cur,
        "SELECT DISTINCT pg_catalog.pg_describe_object(d.classid, d.objid, d.objsubid) FROM pg_catalog.pg_depend d "
        "WHERE d.deptype = 'n' AND ("
        "  (d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.refobjid = ANY(?::pg_catalog.oid[])) "
        "  OR (d.refclassid = 'pg_catalog.pg_proc'::pg_catalog.regclass AND d.refobjid = ANY(?::pg_catalog.oid[]))) "
        "AND NOT (d.classid = 'pg_catalog.pg_rewrite'::pg_catalog.regclass AND EXISTS ("
        "  SELECT 1 FROM pg_catalog.pg_rewrite r WHERE r.oid = d.objid AND r.ev_class = ANY(?::pg_catalog.oid[]))) "
        "AND NOT (d.classid = 'pg_catalog.pg_trigger'::pg_catalog.regclass AND d.objid = ANY(?::pg_catalog.oid[])) "
        "AND NOT (d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.objid = ANY(?::pg_catalog.oid[])) "
        "ORDER BY 1",
        (rel_oids, fn_oids, rel_oids, trg_oids, rel_oids),
    )
    found += [str(r[0]) for r in cur.fetchall()]
    # Procedural bodies are not tracked by pg_depend: scan them.
    execute(
        cur,
        "SELECT n.nspname, p.proname, l.lanname, p.prosrc, pg_catalog.oidvectortypes(p.proargtypes) FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "JOIN pg_catalog.pg_language l ON l.oid = p.prolang "
        "WHERE l.lanname NOT IN ('c', 'internal') "
        "AND n.nspname <> 'information_schema' AND pg_catalog.left(n.nspname, 3) <> 'pg_' "
        "AND NOT (p.oid = ANY(?::pg_catalog.oid[])) "
        "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend e WHERE e.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass "
        "AND e.objid = p.oid AND e.deptype = 'e') "
        "ORDER BY 1, 2",
        (fn_oids,),
    )
    targets = _targets(plan, rules)
    # A function is matview's own only when the matview catalog of its own
    # schema verifiably records it (this catalog for the registered schema;
    # another schema's catalog when it exists and is readable). Every other
    # function whose body mentions the view's objects refuses the drop,
    # whatever search_path it pins or sets: names can be re-resolved at run
    # time (SET LOCAL, set_config, EXECUTE).
    owned: Dict[str, Optional[Set[Tuple[str, str]]]] = {
        schema: _function_signatures([fn for e in catalog.values() for fn in e["function_names"]])
    }
    candidates: List[Tuple[str, str, str, str]] = []
    for ns, name, lang, src, args in cur.fetchall():
        ns_s, name_s = str(ns), str(name)
        label = f"function {ns_s}.{name_s}({args})"
        if str(lang) not in ("plpgsql", "sql"):
            candidates.append((ns_s, name_s, str(args), f"{label} (written in {lang}, which cannot be analyzed)"))
            continue
        try:
            if mentions(str(src or ""), targets, schema, rules):
                candidates.append((ns_s, name_s, str(args), label))
        except sqlglot.errors.TokenError:
            candidates.append((ns_s, name_s, str(args), f"{label} (definition could not be analyzed)"))
    for ns_s, name_s, args, label in candidates:
        if ns_s not in owned:
            owned[ns_s] = _schema_catalog_functions(cur, execute, ns_s, catalog_table)
        recorded = owned[ns_s]
        if recorded is not None and (name_s, "".join(args.split())) in recorded:
            continue  # matview's own, recorded by the catalog of its schema
        found.append(label)
    return found
