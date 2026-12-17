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
from typing import Any, Callable, Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType
from sqlglot.dialects.mysql import MySQL as _MySQLDialect

from .bound_sql import BoundSQL, Slot, bound_sql
from .engines import Dialect, _sqlglot_dialect
from .sql_frontend import quote_sql_identifier

Execute = Callable[[Any, BoundSQL, Sequence[Any]], Any]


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
    """What to drop. ``steps`` depend only on the catalog entry and the objects that exist,
    never on the order a catalog query returns rows (which no engine guarantees without
    ORDER BY): ``drop_view()`` compares them, in order, with the reviewed ones.
    """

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


class _MySQLDefault(_MySQLDialect):
    class Tokenizer(_MySQLDialect.Tokenizer):
        QUOTES = ["'", '"']
        IDENTIFIERS = ["`"]
        STRING_ESCAPES = ["'", '"', "\\"]


class _MySQLAnsi(_MySQLDialect):
    class Tokenizer(_MySQLDialect.Tokenizer):
        QUOTES = ["'"]
        IDENTIFIERS = ["`", '"']
        STRING_ESCAPES = ["'", "\\"]


class _MySQLNoBackslash(_MySQLDialect):
    class Tokenizer(_MySQLDialect.Tokenizer):
        QUOTES = ["'", '"']
        IDENTIFIERS = ["`"]
        STRING_ESCAPES = ["'", '"']


class _MySQLAnsiNoBackslash(_MySQLDialect):
    class Tokenizer(_MySQLDialect.Tokenizer):
        QUOTES = ["'"]
        IDENTIFIERS = ["`", '"']
        STRING_ESCAPES = ["'"]


_MYSQL_MODE_DIALECTS = {
    (False, False): _MySQLDefault,
    (True, False): _MySQLAnsi,
    (False, True): _MySQLNoBackslash,
    (True, True): _MySQLAnsiNoBackslash,
}


def _mysql_dialect_for_mode(mode_str: str) -> _MySQLDialect:
    modes = {m.strip().upper() for m in mode_str.split(",") if m.strip()}
    ansi = "ANSI_QUOTES" in modes or "ANSI" in modes
    no_bs = "NO_BACKSLASH_ESCAPES" in modes
    return _MYSQL_MODE_DIALECTS[(ansi, no_bs)]()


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
        tokens = _mysql_dialect_for_mode(sql_mode).tokenize(sql)
    else:
        tokens = sqlglot.tokenize(sql, read=_sqlglot_dialect(rules.dialect))
    own_schema = rules.stored(schema)
    pending_declared = rules.stored(declared_name) if declared_name else None
    for i, tok in enumerate(tokens):
        if rules.dialect == Dialect.MYSQL and _depth < 3 and tok.comments:
            for comment in tok.comments:
                if comment.startswith("!"):
                    exec_body = comment[1:].lstrip("0123456789")
                    if exec_body and mentions(
                        exec_body, targets, schema, rules, None, qualified_only, _depth + 1, sql_mode=sql_mode
                    ):
                        return True
        if pending_declared is not None and _identifier_like(tok) and not _is_string(tok):
            if rules.written(tok.text, tok.token_type == TokenType.IDENTIFIER) == pending_declared:
                pending_declared = None
                continue
        if _is_string(tok):
            # Command arguments and literals may hold SQL (dynamic SQL, PL/pgSQL
            # statements the SQL tokenizer reads as COMMAND + STRING): scan them too.
            if _depth < 3 and tok.text:
                try:
                    if mentions(
                        tok.text, targets, schema, rules, None, qualified_only, _depth + 1, sql_mode=sql_mode
                    ):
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
        bound_sql(
            "SELECT n.nspname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = pg_catalog.to_regclass(pg_catalog.quote_ident(", Slot.NEXT, "))"
        ),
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
    recorded = {rules.stored(t): i for i, t in enumerate(entry["trigger_names"])}
    triggers: List[str] = []
    for t, n, tbl in rows:
        if t != "trigger":
            continue
        if rules.stored(n) in recorded:
            triggers.append(n)
        elif rules.stored(tbl) in owned:
            raise _user_trigger_error(view, n, tbl, "is attached to it and would be dropped with it")
    triggers.sort(key=lambda n: recorded[rules.stored(n)])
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
    execute(cur, bound_sql("SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA = ", Slot.NEXT), (schema,))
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
    recorded = {rules.stored(t): i for i, t in enumerate(entry["trigger_names"])}
    execute(cur, bound_sql("SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = ", Slot.NEXT), (schema,))
    triggers: List[str] = []
    for n, tbl in cur.fetchall():
        if rules.stored(str(n)) in recorded:
            triggers.append(str(n))
        elif rules.stored(str(tbl)) in owned:
            raise _user_trigger_error(view, str(n), str(tbl), "is attached to it and would be dropped with it")
    triggers.sort(key=lambda n: recorded[rules.stored(n)])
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
        bound_sql(
            "SELECT c.oid, c.relname, c.relkind FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = ", Slot.NEXT, " AND c.relname::text = ANY(", Slot.NEXT, "::text[])"
        ),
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
        fn_name, has_args, fn_args = str(fn).partition("(")
        args_suffix = f"({fn_args}" if has_args else "()"
        execute(
            cur,
            bound_sql(
                "SELECT p.oid, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid) "
                "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = ", Slot.NEXT, " AND p.oid = pg_catalog.to_regprocedure("
                "pg_catalog.quote_ident(", Slot.NEXT, ") || '.' || pg_catalog.quote_ident(", Slot.NEXT, ") || ", Slot.NEXT, ")"
            ),
            (schema, schema, fn_name, args_suffix),
        )
        row = cur.fetchone()
        if row:
            qualified = (
                f"{_ident(schema).sql(dialect='postgres')}."
                f"{_ident(str(row[1])).sql(dialect='postgres')}({row[2]})"
            )
            functions.append((int(row[0]), str(row[1]), f"DROP FUNCTION {qualified};"))
    fn_oids = [f[0] for f in functions]

    # Every trigger on the view's relations, using its functions, or carrying a
    # recorded name. Partition clones (they depend on their parent trigger) go
    # with the parent.
    recorded = set(entry["trigger_names"])
    execute(
        cur,
        bound_sql(
            "SELECT t.oid, t.tgname, t.tgfoid, t.tgrelid, n.nspname, c.relname, "
            "EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_catalog.pg_trigger'::pg_catalog.regclass "
            "AND d.objid = t.oid AND d.refclassid = 'pg_catalog.pg_trigger'::pg_catalog.regclass) "
            "FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE NOT t.tgisinternal AND (t.tgrelid = ANY(", Slot.NEXT, "::pg_catalog.oid[]) "
            "OR t.tgfoid = ANY(", Slot.NEXT, "::pg_catalog.oid[]) OR t.tgname::text = ANY(", Slot.NEXT, "::text[])) "
            "ORDER BY n.nspname, c.relname, t.tgname"
        ),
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


_MYSQL_NOT_FOUND_ERRNOS: FrozenSet[int] = frozenset({
    1049,  # ER_BAD_DB_ERROR (Unknown database)
    1146,  # ER_NO_SUCH_TABLE (Table/view doesn't exist)
    1305,  # ER_SP_DOES_NOT_EXIST (PROCEDURE/FUNCTION does not exist)
    1360,  # ER_TRG_DOES_NOT_EXIST (Trigger does not exist)
    1539,  # ER_EVENT_DOES_NOT_EXIST (Unknown event)
})


def _is_mysql_not_found_error(exc: Exception) -> bool:
    """True only when MySQL/MariaDB reports the target object or its database was
    concurrently dropped between information_schema enumeration and SHOW CREATE."""
    errno = getattr(exc, "errno", None)
    if isinstance(errno, int):
        return errno in _MYSQL_NOT_FOUND_ERRNOS
    if exc.args and isinstance(exc.args[0], int):
        return exc.args[0] in _MYSQL_NOT_FOUND_ERRNOS
    return False


def _mysql_qual(schema_name: str, obj_name: str) -> str:
    return f"{_ident(schema_name).sql(dialect='mysql')}.{_ident(obj_name).sql(dialect='mysql')}"


_MYSQL_SYSTEM_SCHEMAS = ("mysql", "sys", "information_schema", "performance_schema")
_MYSQL_ALL_PRIVILEGES = frozenset({"ALL", "ALL PRIVILEGES"})


def _mysql_global_privileges(cur: Any, sql_mode: str) -> Optional[Set[str]]:
    """Privileges held on every user database: ``ON *.*`` grants from
    ``SHOW GRANTS`` (sqlglot tokens) minus those a partial revoke
    (``partial_revokes=ON``) takes away on a non-system database.

    Returns ``None`` if ``SHOW GRANTS`` fails or cannot be tokenized (fail closed).
    """
    try:
        cur.execute("SHOW GRANTS")
        rows = cur.fetchall()
    except Exception:
        return None
    dialect = _mysql_dialect_for_mode(sql_mode)
    privs: Set[str] = set()
    revoked: Set[str] = set()
    for row in rows:
        if not row or not row[0]:
            continue
        try:
            tokens = dialect.tokenize(str(row[0]))
        except sqlglot.errors.TokenError:
            return None
        verb = tokens[0].text.upper() if tokens else ""
        if verb not in ("GRANT", "REVOKE"):
            continue
        # "<verb> <privileges> ON <database or *> . * ..."
        for on_idx in range(1, len(tokens) - 3):
            if (
                tokens[on_idx].token_type == TokenType.ON
                and tokens[on_idx + 2].token_type == TokenType.DOT
                and tokens[on_idx + 3].token_type == TokenType.STAR
            ):
                break
        else:
            continue
        database = tokens[on_idx + 1]
        if verb == "GRANT":
            if database.token_type != TokenType.STAR:
                continue
        elif database.text.lower() in _MYSQL_SYSTEM_SCHEMAS:
            continue
        listed: Set[str] = set()
        cur_parts: List[str] = []
        for tok in tokens[1:on_idx]:
            if tok.token_type == TokenType.COMMA:
                listed.add(" ".join(cur_parts))
                cur_parts = []
            else:
                cur_parts.append(tok.text.upper())
        listed.add(" ".join(cur_parts))
        (privs if verb == "GRANT" else revoked).update(listed)
    if revoked & _MYSQL_ALL_PRIVILEGES:
        return set()
    if revoked and privs & _MYSQL_ALL_PRIVILEGES:
        privs = (privs - _MYSQL_ALL_PRIVILEGES) | {"SHOW VIEW", "TRIGGER", "EVENT", "SELECT"}
    return privs - revoked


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
        found.append("session sql_mode could not be read (definitions may be mis-tokenized)")
        session_sql_mode = ""

    # Verify global visibility privileges: without them, information_schema
    # silently omits other databases' views, triggers, routines, or events.
    global_privs = _mysql_global_privileges(cur, session_sql_mode)
    if global_privs is None:
        found.append(
            "other databases' objects may be hidden from this user "
            "(could not verify global privileges; grant SHOW VIEW, TRIGGER, EVENT, SHOW_ROUTINE ON *.*)"
        )
    else:
        has_all = "ALL PRIVILEGES" in global_privs or "ALL" in global_privs
        if not (has_all or "SHOW VIEW" in global_privs):
            found.append(
                "other databases' views may be hidden from this user "
                "(missing global SHOW VIEW privilege, or revoked on a database: GRANT SHOW VIEW ON *.*)"
            )
        if not (has_all or "TRIGGER" in global_privs):
            found.append(
                "other databases' triggers may be hidden from this user "
                "(missing global TRIGGER privilege, or revoked on a database: GRANT TRIGGER ON *.*)"
            )
        if not (has_all or "EVENT" in global_privs):
            found.append(
                "other databases' events may be hidden from this user "
                "(missing global EVENT privilege, or revoked on a database: GRANT EVENT ON *.*)"
            )
        if not (
            has_all
            or "SHOW_ROUTINE" in global_privs
            or "SHOW ROUTINE" in global_privs
            or "SHOW CREATE ROUTINE" in global_privs
            or "SELECT" in global_privs
            or "ALTER ROUTINE" in global_privs
            or "CREATE ROUTINE" in global_privs
        ):
            found.append(
                "other databases' routines may be hidden from this user "
                "(missing global SHOW_ROUTINE/SELECT privilege: GRANT SHOW_ROUTINE ON *.*)"
            )

    system = "(" + ", ".join(f"'{name}'" for name in _MYSQL_SYSTEM_SCHEMAS) + ")"
    schema_low = schema.lower()

    def _scan(label: str, definition: Optional[str], sql_mode: str, declared_name: Optional[str], qualified_only: bool) -> None:
        if not definition:
            found.append(f"{label} (its definition is hidden from this user)")
            return
        try:
            if mentions(
                definition, targets, schema, rules,
                declared_name=declared_name, qualified_only=qualified_only, sql_mode=sql_mode,
            ):
                found.append(label)
        except sqlglot.errors.TokenError:
            found.append(f"{label} (definition could not be analyzed)")

    def _check_or_need_show(def_s: str, mode_s: str, here: bool) -> Tuple[bool, bool]:
        """Scan an information_schema body and decide if SHOW CREATE is needed.

        Returns ``(need_show, matched)``. MySQL 8.4/9.x garbles doubled quote
        characters in information_schema bodies (backticks, or double quotes
        under ANSI_QUOTES), so we fall back to SHOW CREATE whenever a quoted
        identifier delimiter appears in the registered schema or in a cross-DB
        object that matches/mentions ``schema`` or fails to tokenize.
        """
        has_quote = ("`" in def_s) or ("ANSI_QUOTES" in mode_s.upper() and '"' in def_s)
        if not def_s or (here and has_quote):
            return True, False
        try:
            matched = mentions(def_s, targets, schema, rules, qualified_only=not here, sql_mode=mode_s)
        except sqlglot.errors.TokenError:
            return True, False
        if has_quote and (matched or schema_low in def_s.lower() or "`" in schema or '"' in schema):
            return True, False
        return False, matched

    # 1. Views: MySQL/MariaDB always store information_schema.VIEWS.VIEW_DEFINITION
    # (and SHOW CREATE VIEW) in default mode (backslash escapes, backtick identifiers),
    # independent of the dropping session's sql_mode.
    cur.execute(
        f"SELECT TABLE_SCHEMA, TABLE_NAME, VIEW_DEFINITION FROM information_schema.VIEWS "
        f"WHERE TABLE_SCHEMA NOT IN {system} ORDER BY 1, 2"
    )
    for obj_schema, name, definition in cur.fetchall():
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        if here and rules.stored(name_s) in recorded["view"]:
            continue
        label = f"view {obj_schema_s}.{name_s}"
        def_s = str(definition) if definition else ""
        if def_s:
            try:
                if mentions(def_s, targets, schema, rules, qualified_only=not here, sql_mode=""):
                    found.append(label)
                continue
            except sqlglot.errors.TokenError:
                pass
        try:
            cur.execute(f"SHOW CREATE VIEW {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            show_def = str(row[1]) if row and len(row) > 1 and row[1] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        # SHOW CREATE VIEW omits the qualifier for tables in the caller's current DB (schema).
        _scan(label, show_def, "", name_s, qualified_only=False)

    # 2. Triggers
    cur.execute(
        f"SELECT TRIGGER_SCHEMA, TRIGGER_NAME, ACTION_STATEMENT, SQL_MODE FROM information_schema.TRIGGERS "
        f"WHERE TRIGGER_SCHEMA NOT IN {system} ORDER BY 1, 2"
    )
    for obj_schema, name, definition, trg_mode in cur.fetchall():
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        if here and rules.stored(name_s) in recorded["trigger"]:
            continue
        label = f"trigger {obj_schema_s}.{name_s}"
        def_s = str(definition) if definition else ""
        mode_s = str(trg_mode or "")
        need_show, matched = _check_or_need_show(def_s, mode_s, here)
        if not need_show:
            if matched:
                found.append(label)
            continue
        try:
            cur.execute(f"SHOW CREATE TRIGGER {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            show_mode = str(row[1] or "") if row and len(row) > 1 else mode_s
            show_def = str(row[2]) if row and len(row) > 2 and row[2] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _scan(label, show_def, show_mode, name_s, qualified_only=not here)

    # 3. Routines (procedures & functions)
    cur.execute(
        f"SELECT ROUTINE_SCHEMA, ROUTINE_NAME, ROUTINE_TYPE, ROUTINE_DEFINITION, SQL_MODE "
        f"FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA NOT IN {system} ORDER BY 1, 2, 3"
    )
    for obj_schema, name, rtype, definition, r_mode in cur.fetchall():
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        label = f"routine {obj_schema_s}.{name_s}"
        def_s = str(definition) if definition else ""
        mode_s = str(r_mode or "")
        need_show, matched = _check_or_need_show(def_s, mode_s, here)
        if not need_show:
            if matched:
                found.append(label)
            continue
        rtype_u = str(rtype or "").upper()
        if rtype_u not in ("PROCEDURE", "FUNCTION"):
            found.append(f"{label} (unknown routine type {rtype_u!r})")
            continue
        try:
            cur.execute(f"SHOW CREATE {rtype_u} {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            show_mode = str(row[1] or "") if row and len(row) > 1 else mode_s
            show_def = str(row[2]) if row and len(row) > 2 and row[2] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _scan(label, show_def, show_mode, name_s, qualified_only=not here)

    # 4. Events
    cur.execute(
        f"SELECT EVENT_SCHEMA, EVENT_NAME, EVENT_DEFINITION, SQL_MODE "
        f"FROM information_schema.EVENTS WHERE EVENT_SCHEMA NOT IN {system} ORDER BY 1, 2"
    )
    for obj_schema, name, definition, e_mode in cur.fetchall():
        obj_schema_s, name_s = str(obj_schema), str(name)
        here = rules.same(obj_schema_s, schema)
        label = f"event {obj_schema_s}.{name_s}"
        def_s = str(definition) if definition else ""
        mode_s = str(e_mode or "")
        need_show, matched = _check_or_need_show(def_s, mode_s, here)
        if not need_show:
            if matched:
                found.append(label)
            continue
        try:
            cur.execute(f"SHOW CREATE EVENT {_mysql_qual(obj_schema_s, name_s)}")
            row = cur.fetchone()
            show_mode = str(row[1] or "") if row and len(row) > 1 else mode_s
            show_def = str(row[3]) if row and len(row) > 3 and row[3] else None
        except Exception as exc:
            if not _is_mysql_not_found_error(exc):
                found.append(f"{label} (its definition is hidden or could not be read)")
            continue
        _scan(label, show_def, show_mode, name_s, qualified_only=not here)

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
        bound_sql(
            "SELECT c.oid FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = ", Slot.NEXT, " AND c.relname = ", Slot.NEXT, " AND c.relkind IN ('r', 'p') "
            "AND pg_catalog.has_table_privilege(c.oid, 'SELECT')"
        ),
        (schema, catalog_table),
    )
    if not cur.fetchall():
        return None
    qualified = (
        f"{_ident(schema).sql(dialect='postgres')}."
        f"{_ident(catalog_table).sql(dialect='postgres')}"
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
        bound_sql(
            "SELECT DISTINCT pg_catalog.pg_describe_object(d.classid, d.objid, d.objsubid) FROM pg_catalog.pg_depend d "
            "WHERE d.deptype = 'n' AND ("
            "  (d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.refobjid = ANY(", Slot.NEXT, "::pg_catalog.oid[])) "
            "  OR (d.refclassid = 'pg_catalog.pg_proc'::pg_catalog.regclass AND d.refobjid = ANY(", Slot.NEXT, "::pg_catalog.oid[]))) "
            "AND NOT (d.classid = 'pg_catalog.pg_rewrite'::pg_catalog.regclass AND EXISTS ("
            "  SELECT 1 FROM pg_catalog.pg_rewrite r WHERE r.oid = d.objid AND r.ev_class = ANY(", Slot.NEXT, "::pg_catalog.oid[]))) "
            "AND NOT (d.classid = 'pg_catalog.pg_trigger'::pg_catalog.regclass AND d.objid = ANY(", Slot.NEXT, "::pg_catalog.oid[])) "
            "AND NOT (d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.objid = ANY(", Slot.NEXT, "::pg_catalog.oid[])) "
            "ORDER BY 1"
        ),
        (rel_oids, fn_oids, rel_oids, trg_oids, rel_oids),
    )
    found += [str(r[0]) for r in cur.fetchall()]
    # Procedural bodies are not tracked by pg_depend: scan them.
    execute(
        cur,
        bound_sql(
            "SELECT n.nspname, p.proname, l.lanname, p.prosrc, pg_catalog.oidvectortypes(p.proargtypes) FROM pg_catalog.pg_proc p "
            "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "JOIN pg_catalog.pg_language l ON l.oid = p.prolang "
            "WHERE l.lanname NOT IN ('c', 'internal') "
            "AND n.nspname <> 'information_schema' AND pg_catalog.left(n.nspname, 3) <> 'pg_' "
            "AND NOT (p.oid = ANY(", Slot.NEXT, "::pg_catalog.oid[])) "
            "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend e WHERE e.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass "
            "AND e.objid = p.oid AND e.deptype = 'e') "
            "ORDER BY 1, 2"
        ),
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
