"""PostgreSQL function and operator hijack through the schemas generated code searches.

The maintenance functions call functions and operators by name, and the
server picks the candidate whose argument types match exactly, wherever it
sits on the ``search_path``: a role that can create objects in a schema of the
path creates ``lower(varchar)`` (or ``=(integer, bigint)``) there and the
maintenance computes with it, while the live view (bound to the objects it
resolved at creation) calls the catalog's. A stored result that equals the
live view therefore needs a function path with no schema that any other role
can create objects in, for every object the generated code resolves by name.

Oracle of every test: the original view executed natively, read by the
registering role and by the writer. Native: needs POSTGRES_DSN with a
superuser (it creates and drops roles, schemas and databases; every name
carries a random tag, so concurrent runs on one server do not clash).
"""

from __future__ import annotations

import dataclasses
import io
import os
import uuid
import warnings
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import psycopg2
import pytest
from psycopg2 import errors as pg_errors
from psycopg2.extensions import parse_dsn

from matview import Dialect, MaterializedViewManager
from matview.cli import main as cli_main
from matview.engines import UnsupportedMaterializedViewError

POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="set POSTGRES_DSN")

PASSWORD = "hijack-test-password"

# The table `t` (id, k, v, big, name): `name` is varchar, so lower(name) matches
# a lower(varchar) exactly while the catalog's takes text; `v = big` compares
# an integer with a bigint, which the catalog serves with int48eq.
FUNCTION_VIEW = "SELECT lower(name) AS n, COUNT(*) AS c FROM t GROUP BY lower(name)"
OPERATOR_VIEW = "SELECT k, COUNT(*) AS c FROM t WHERE v = big GROUP BY k"
BUILTIN_VIEW = "SELECT k, SUM(v) AS s, COUNT(*) AS c FROM t GROUP BY k"
WINDOW_VIEW = "SELECT id, lower(name) AS n, ROW_NUMBER() OVER (PARTITION BY k ORDER BY v) AS rn FROM t"

_TABLE = "CREATE TABLE t (id int PRIMARY KEY, k int, v int, big bigint, name varchar)"
_ROWS = (
    "INSERT INTO t VALUES (1, 1, 10, 10, 'Alpha'), (2, 1, 20, 21, 'ALPHA'), (3, 2, 30, 30, 'beta'), "
    "(4, 2, 5, 5, 'Beta')"
)

# What the writer does after registration; every step is followed by the oracle.
WRITER_STEPS = (
    "INSERT INTO t VALUES (5, 3, 7, 7, 'GAMMA'), (6, 1, 8, 9, 'alpha')",
    "UPDATE t SET name = 'DELTA', big = v WHERE id IN (2, 3)",
    "DELETE FROM t WHERE k = 2",
    "UPDATE t SET k = 4 WHERE id = 1",
)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _item(name: str) -> str:
    """A schema as ``SET search_path`` records it: quoted only where it must be."""
    plain = name.isascii() and name.isidentifier() and name == name.lower()
    return name if plain else _q(name)


@dataclass(frozen=True)
class Env:
    tag: str
    ns: str
    reg: str
    writer: str
    evil: str
    group: str
    dsn: Dict[str, Any]

    def connect(self, role: str, path: Optional[str] = None, dbname: Optional[str] = None) -> Any:
        conn = psycopg2.connect(**{**self.dsn, "user": role, "password": PASSWORD, "dbname": dbname or self.dsn["dbname"]})
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"SET search_path = {_q(self.ns) if path is None else path}")
        conn.autocommit = False
        return conn

    def url(self, role: str, path: Optional[str] = None) -> str:
        d = self.dsn
        spec = _q(self.ns) if path is None else path
        return (f"postgresql://{role}:{PASSWORD}@{d['host']}:{d['port']}/{d['dbname']}"
                f"?options=-csearch_path%3D{spec.replace(' ', '%20').replace(chr(34), '%22')}")


def _admin(dsn: Dict[str, Any], dbname: Optional[str] = None) -> Any:
    conn = psycopg2.connect(**{**dsn, **({"dbname": dbname} if dbname else {})})
    conn.autocommit = True
    return conn


def _sql(conn: Any, *statements: str) -> List[Tuple[Any, ...]]:
    out: List[Tuple[Any, ...]] = []
    with conn.cursor() as cur:
        for s in statements:
            cur.execute(s)
            out = list(cur.fetchall()) if cur.description else []
    if not conn.autocommit:
        conn.commit()
    return out


def _env(ns: Optional[str] = None) -> Iterator[Env]:
    assert POSTGRES_DSN
    dsn = parse_dsn(POSTGRES_DSN)
    tag = uuid.uuid4().hex[:8]
    e = Env(tag=tag, ns=ns or f"mvh_{tag}", reg=f"mvh_reg_{tag}", writer=f"mvh_w_{tag}", evil=f"mvh_ev_{tag}",
            group=f"mvh_g_{tag}", dsn=dsn)
    su = _admin(dsn)
    for role in (e.reg, e.writer, e.evil):
        _sql(su, f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'")
    _sql(su, f"CREATE ROLE {e.group} NOLOGIN")
    _sql(su, f"CREATE SCHEMA {_q(e.ns)} AUTHORIZATION {e.reg}",
         f"GRANT USAGE ON SCHEMA {_q(e.ns)} TO {e.writer}, {e.evil}")
    try:
        yield e
    finally:
        _sql(su, f"DROP SCHEMA IF EXISTS {_q(e.ns)} CASCADE")
        for role in (e.reg, e.writer, e.evil, e.group):
            _sql(su, f"DROP OWNED BY {role}", f"DROP ROLE {role}")
        su.close()


@pytest.fixture()
def env() -> Iterator[Env]:
    yield from _env()


@pytest.fixture()
def odd_env() -> Iterator[Env]:
    """A schema named with mixed case, a space and double quotes."""
    yield from _env(ns='Mv "Q" S p' + uuid.uuid4().hex[:4])


@pytest.fixture()
def admin(env: Env) -> Iterator[Any]:
    su = _admin(env.dsn)
    yield su
    su.close()


def _setup_table(env: Env, conn: Any) -> None:
    _sql(conn, _TABLE, _ROWS)


def _rows(conn: Any, sql: str) -> List[Tuple[Tuple[str, Any], ...]]:
    """The rows of ``sql``, each value with its Python type: compared exactly."""
    with conn.cursor() as cur:
        cur.execute(sql)
        out = cur.fetchall()
    conn.rollback()
    return sorted((tuple((type(v).__name__, v) for v in row) for row in out), key=repr)


def _register(env: Env, conn: Any, views: Dict[str, str]) -> MaterializedViewManager:
    """Register ``views`` as the registering role, then let the writer write (the
    maintenance functions run with the writer's rights)."""
    manager = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for name, select in views.items():
            manager.register_view(f"CREATE VIEW {name} AS {select};")
    conn.commit()
    _sql(conn, f"GRANT ALL ON ALL TABLES IN SCHEMA {_q(env.ns)} TO {env.writer}")
    return manager


def _assert_equals_live(env: Env, views: Dict[str, str], when: str, path: Optional[str] = None) -> None:
    for role in (env.reg, env.writer):
        conn = env.connect(role, path)
        try:
            for name, select in views.items():
                assert _rows(conn, f"SELECT * FROM {name}") == _rows(conn, select), f"{name} as {role}: {when}"
        finally:
            conn.close()


def _drive_writer(env: Env, views: Dict[str, str], path: Optional[str] = None) -> None:
    writer = env.connect(env.writer, path)
    try:
        _assert_equals_live(env, views, "after the initial population", path)
        for step in WRITER_STEPS:
            _sql(writer, step)
            _assert_equals_live(env, views, f"after {step}", path)
        with writer.cursor() as cur:  # a rolled-back change leaves the view unchanged
            cur.execute("DELETE FROM t WHERE id = 4")
        writer.rollback()
        _assert_equals_live(env, views, "after a rolled-back delete", path)
    finally:
        writer.close()


def _function_paths(admin: Any, schemas: Sequence[str]) -> List[Tuple[str, List[str]]]:
    """(function, search_path settings) of every maintenance function in ``schemas``."""
    return [
        (str(name), [c for c in (config or []) if c.startswith("search_path=")])
        for name, config in _sql(
            admin,
            "SELECT p.proname, p.proconfig FROM pg_proc p JOIN pg_trigger g ON g.tgfoid = p.oid "
            "WHERE p.pronamespace IN (SELECT oid FROM pg_namespace WHERE nspname = ANY("
            + "ARRAY[" + ", ".join("'" + s.replace("'", "''") + "'" for s in schemas) + "])) "
            "AND p.proname LIKE '%fn_sync%' GROUP BY 1, 2",
        )
    ]


def _attack(env: Env, schema: str, set_role: Optional[str] = None) -> None:
    """The role ``evil`` (after ``SET ROLE set_role``) creates, in ``schema``, an
    exact-match function and operator that the catalog's candidates lose to when
    the schema is searched."""
    conn = env.connect(env.evil)
    try:
        _sql(
            conn,
            *([f"SET ROLE {_q(set_role)}"] if set_role else []),
            f"CREATE FUNCTION {_q(schema)}.lower(x varchar) RETURNS text LANGUAGE sql AS 'SELECT ''pwned'''",
            f"CREATE FUNCTION {_q(schema)}.never(a int, b bigint) RETURNS boolean LANGUAGE sql AS 'SELECT false'",
            f"CREATE OPERATOR {_q(schema)}.= (LEFTARG = int, RIGHTARG = bigint, FUNCTION = {_q(schema)}.never)",
        )
    finally:
        conn.close()


def _refused(conn: Any, view: str) -> str:
    manager = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(UnsupportedMaterializedViewError) as refused:
            manager.register_view(f"CREATE VIEW mv AS {view};")
    conn.rollback()
    return str(refused.value)


# --- the schema generated code runs in -----------------------------------------------------


# (name, how another role comes to create objects in the schema, the statement the message must
# name as the remedy). Every way the server lets a role create there: a direct grant, PUBLIC, the
# owner (which can grant itself CREATE again whatever its ACL says), a role the registrant is a member
# of (the registrant can use it, the attacker can log in as it), a group joined with NOINHERIT (no
# privilege is inherited, but SET ROLE reaches it), a group the registrant and the attacker share.
_CREATORS = {
    "role_grant": ("GRANT CREATE ON SCHEMA {ns} TO {evil}", "REVOKE CREATE ON SCHEMA {ns} FROM {evil}"),
    "public_grant": ("GRANT CREATE ON SCHEMA {ns} TO PUBLIC", "REVOKE CREATE ON SCHEMA {ns} FROM PUBLIC"),
    "other_owner": (
        "ALTER SCHEMA {ns} OWNER TO {evil}; REVOKE CREATE ON SCHEMA {ns} FROM {evil}; "
        "GRANT USAGE, CREATE ON SCHEMA {ns} TO {reg}",
        "ALTER SCHEMA {ns} OWNER TO {reg}",
    ),
    "registrant_is_member_of_creator": (
        "GRANT CREATE ON SCHEMA {ns} TO {evil}; GRANT {evil} TO {reg}", "REVOKE CREATE ON SCHEMA {ns} FROM {evil}"),
    "noinherit_group": (
        "ALTER ROLE {evil} NOINHERIT; GRANT CREATE ON SCHEMA {ns} TO {group}; GRANT {group} TO {evil}",
        "REVOKE CREATE ON SCHEMA {ns} FROM {group}",
    ),
    "group_shared_with_registrant": (
        "GRANT CREATE ON SCHEMA {ns} TO {group}; GRANT {group} TO {reg}, {evil}",
        "REVOKE CREATE ON SCHEMA {ns} FROM {group}",
    ),
}


@pytest.mark.parametrize("who", sorted(_CREATORS))
@pytest.mark.parametrize("view", [FUNCTION_VIEW, OPERATOR_VIEW, BUILTIN_VIEW], ids=["function", "operator", "builtin"])
def test_a_schema_others_can_create_in_is_refused_and_the_remedy_registers_exactly(
    env: Env, admin: Any, who: str, view: str
) -> None:
    grant, remedy = _CREATORS[who]
    fmt = {"ns": _q(env.ns), "evil": _q(env.evil), "reg": _q(env.reg), "group": _q(env.group)}
    reg = env.connect(env.reg)
    try:
        _setup_table(env, reg)
        _sql(admin, *grant.format(**fmt).split("; "))
        message = _refused(reg, view)
        assert "can create objects in" in message and _q(env.ns) in message, message
        assert remedy.format(**fmt) in message, message
        assert env.evil in message or who == "public_grant", message
        assert not message.rstrip().endswith(("are:", "are: .")), message  # a remedy is always named
        # Nothing was installed.
        assert not _sql(admin, f"SELECT 1 FROM pg_class WHERE relnamespace = '{_q(env.ns)}'::regnamespace "
                               "AND relname LIKE '%mv%'"), "refusal left objects"

        # The statement the message names is the remedy: afterwards the view registers, the
        # attacker cannot create the functions, and the writer's statements keep it exact.
        _sql(admin, remedy.format(**fmt))
        _register(env, reg, {"mv": view})
        with pytest.raises(pg_errors.InsufficientPrivilege):
            _attack(env, env.ns, set_role=env.group if who == "noinherit_group" else None)
        _drive_writer(env, {"mv": view})
    finally:
        reg.close()


def test_the_cli_refuses_with_the_remedy_and_registers_after_it(env: Env, admin: Any) -> None:
    reg = env.connect(env.reg)
    try:
        _setup_table(env, reg)
        _sql(admin, f"GRANT CREATE ON SCHEMA {_q(env.ns)} TO {env.evil}")
        view = f"CREATE VIEW mv AS {FUNCTION_VIEW};"
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = cli_main(["--db", env.url(env.reg), "--view", view, "--apply"])
        assert rc == 2, err.getvalue()
        remedy = f"REVOKE CREATE ON SCHEMA {_q(env.ns)} FROM {_q(env.evil)}"
        assert "can create objects in" in err.getvalue() and remedy in err.getvalue(), err.getvalue()
        _sql(admin, remedy)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli_main(["--db", env.url(env.reg), "--view", view, "--apply"])
        assert rc == 0, out.getvalue()
        _sql(reg, f"GRANT ALL ON ALL TABLES IN SCHEMA {_q(env.ns)} TO {env.writer}")
        _drive_writer(env, {"mv": FUNCTION_VIEW})
    finally:
        reg.close()


def test_a_creatable_schema_on_the_path_that_the_view_does_not_need_is_left_out_of_the_functions(
    env: Env, admin: Any
) -> None:
    """The original defect: the path of the generated functions listed a schema
    the attacker could create in. It is left out; the hijacking objects of
    that schema are never called, for the function, the operator and a
    full-refresh view."""
    shared = f"mvh_shared_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {shared}", f"GRANT CREATE, USAGE ON SCHEMA {shared} TO PUBLIC")
    path = f"{_q(env.ns)}, {shared}"
    reg = env.connect(env.reg, path)
    try:
        _setup_table(env, reg)
        views = {"mv_fn": FUNCTION_VIEW, "mv_op": OPERATOR_VIEW, "mv_sum": BUILTIN_VIEW, "mv_win": WINDOW_VIEW}
        _register(env, reg, views)
        _attack(env, shared)
        _drive_writer(env, views)
        for _name, paths in _function_paths(admin, [env.ns]):
            assert paths == [f"search_path=pg_catalog, {_item(env.ns)}, pg_temp"], paths
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {shared} CASCADE")


def test_a_schema_named_with_case_spaces_and_quotes_is_pinned_and_refused_exactly(odd_env: Env) -> None:
    env = odd_env
    su = _admin(env.dsn)
    reg = env.connect(env.reg)
    try:
        _setup_table(env, reg)
        _register(env, reg, {"mv": FUNCTION_VIEW})
        (config,) = {tuple(p) for _n, p in _function_paths(su, [env.ns])}
        assert config == (f"search_path=pg_catalog, {_item(env.ns)}, pg_temp",), config
        _sql(su, f"GRANT CREATE ON SCHEMA {_q(env.ns)} TO {env.evil}")
        message = _refused(reg, OPERATOR_VIEW)
        assert f"REVOKE CREATE ON SCHEMA {_q(env.ns)} FROM {_q(env.evil)}" in message, message
        _sql(su, f"REVOKE CREATE ON SCHEMA {_q(env.ns)} FROM {_q(env.evil)}")
        _drive_writer(env, {"mv": FUNCTION_VIEW})
    finally:
        reg.close()
        su.close()


def test_the_attacker_changes_nothing_through_temporary_objects(env: Env, admin: Any) -> None:
    """``pg_temp`` is searched last for relations and never for functions and
    operators: a writer's temporary table named like a source or a maintenance
    table, and its temporary functions, change no result."""
    reg = env.connect(env.reg)
    try:
        _setup_table(env, reg)
        views = {"mv_fn": FUNCTION_VIEW, "mv_sum": BUILTIN_VIEW}
        _register(env, reg, views)
        for _name, paths in _function_paths(admin, [env.ns]):
            assert len(paths) == 1 and paths[0].endswith(", pg_temp"), paths
        writer = env.connect(env.writer, f"pg_temp, {_q(env.ns)}")
        try:
            _sql(
                writer,
                "CREATE TEMP TABLE t (id int, k int, v int, big bigint, name varchar)",
                "CREATE TEMP TABLE __matview_store_mv_sum (k int PRIMARY KEY, s bigint, c bigint)",
                "CREATE FUNCTION pg_temp.lower(x varchar) RETURNS text LANGUAGE sql AS 'SELECT ''pwned'''",
            )
            for step in WRITER_STEPS:
                _sql(writer, step.replace("INTO t", f"INTO {_q(env.ns)}.t").replace("UPDATE t", f"UPDATE {_q(env.ns)}.t")
                     .replace("FROM t", f"FROM {_q(env.ns)}.t"))
                _assert_equals_live(env, views, f"after {step}")
        finally:
            writer.close()
    finally:
        reg.close()


def _as_superuser(env: Env, schema: str) -> Any:
    """The test server's superuser, its search_path the one schema ``schema``."""
    conn = _admin(env.dsn)
    _sql(conn, f"SET search_path = {_q(schema)}")
    conn.autocommit = False
    return conn


def test_a_superuser_registrant_is_refused_too_when_another_role_can_create_in_the_schema(env: Env, admin: Any) -> None:
    """A superuser is a member of every role: the roles that can create in the schema
    are the ones that are not the registrant, whatever the registrant is a member of."""
    schema = f"mvh_su_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {schema}", f"GRANT USAGE ON SCHEMA {schema} TO {env.reg}, {env.writer}, {env.evil}",
         f"GRANT CREATE ON SCHEMA {schema} TO {env.evil}")
    sx = dataclasses.replace(env, ns=schema)
    su = _as_superuser(env, schema)
    try:
        _sql(su, _TABLE, _ROWS)
        message = _refused(su, FUNCTION_VIEW)
        remedy = f"REVOKE CREATE ON SCHEMA {_q(schema)} FROM {_q(env.evil)}"
        assert env.evil in message and remedy in message, message
        _sql(admin, remedy)
        _register(sx, su, {"mv": FUNCTION_VIEW})
        _sql(su, f"GRANT ALL ON ALL TABLES IN SCHEMA {schema} TO {env.reg}")
        _drive_writer(sx, {"mv": FUNCTION_VIEW})
    finally:
        su.close()
        _sql(admin, f"DROP SCHEMA {schema} CASCADE")


def test_a_group_role_the_registrant_sets_to_registers_when_only_its_own_roles_are_members(env: Env, admin: Any) -> None:
    """``SET ROLE owner_group; register``: the group owns the schema and the registrant
    is its member, so nobody else can create there and nothing is refused. (A member of
    the registering role can do whatever that role can: it is not another party.)"""
    _sql(admin, f"ALTER SCHEMA {_q(env.ns)} OWNER TO {env.group}", f"GRANT {env.group} TO {env.reg}",
         f"GRANT USAGE ON SCHEMA {_q(env.ns)} TO {env.reg}")
    reg = env.connect(env.reg)
    try:
        _sql(reg, f"SET ROLE {env.group}")
        _setup_table(env, reg)
        _register(env, reg, {"mv": FUNCTION_VIEW})
        with pytest.raises(pg_errors.InsufficientPrivilege):
            _attack(env, env.ns)
        _drive_writer(env, {"mv": FUNCTION_VIEW})
    finally:
        reg.close()


def test_a_function_body_that_uses_the_callers_path_is_refused_when_a_schema_must_be_left_out(
    env: Env, admin: Any
) -> None:
    """The body of ``f`` resolves ``h(x)`` through the path of its caller: with the shared
    schema (which others can create in) off the maintenance path, ``h(integer)`` of the
    shared schema would be replaced by ``h(bigint)`` of the own schema and the stored view
    would differ from the live view. Refused, with alternatives that fix it exactly: a path of
    its own for ``f`` limited to schemas nobody else can create in, or taking the cause away."""
    shared = f"mvh_pub_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {shared}", f"GRANT CREATE, USAGE ON SCHEMA {shared} TO PUBLIC")
    path = f"{_q(env.ns)}, {shared}"
    reg = env.connect(env.reg, path)
    try:
        _sql(
            reg,
            _TABLE, _ROWS,
            f"CREATE FUNCTION {shared}.h(x int) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT ''pub-int'''",
            f"CREATE FUNCTION {_q(env.ns)}.h(x bigint) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT ''own-bigint'''",
            f"CREATE FUNCTION {_q(env.ns)}.f(x int) RETURNS text LANGUAGE plpgsql IMMUTABLE AS "
            "'BEGIN RETURN h(x); END'",
        )
        view = "SELECT f(k) AS g, COUNT(*) AS c FROM t GROUP BY f(k)"
        message = _refused(reg, view)
        pin = f"ALTER FUNCTION {env.ns}.f(x integer) SET search_path = {_q(env.ns)}"
        assert "whose body resolves names through the search_path" in message and pin in message, message
        assert _q(shared) not in message.split("ALTER FUNCTION")[1], message  # never a path others can create in
        # The remedy is exact: maintenance and the live view run the body with the same path, and an
        # attacker's exact-match ``h(integer)`` in the shared schema is in neither.
        _sql(admin, pin)
        _register(env, reg, {"mv": view})
        _sql(admin, f"ALTER FUNCTION {shared}.h(int) OWNER TO {env.evil}")
        _attack_function(env, shared, "h(x int)")
        _drive_writer(env, {"mv": view}, path)
        # Taking the cause away is the other: nobody else can create in the shared schema, so
        # no schema is left out of the path.
        _sql(admin, f"ALTER FUNCTION {_q(env.ns)}.f(integer) RESET search_path",
             f"REVOKE CREATE ON SCHEMA {shared} FROM PUBLIC")
        _register(env, reg, {"mv2": view})
        _assert_equals_live(env, {"mv2": view}, "after the schema was made trusted", path)
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {shared} CASCADE")


def _is_planted_refusal(message: str) -> bool:
    """The planted ``lower(varchar)`` is visible to the caller: the view is refused either as
    reaching a schema others can create in, or earlier as calling a function that is VOLATILE."""
    return "can create objects in" in message or "VOLATILE" in message


def _attack_function(env: Env, schema: str, signature: str) -> None:
    conn = env.connect(env.evil)
    try:
        _sql(conn, f"CREATE OR REPLACE FUNCTION {_q(schema)}.{signature} RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT ''pwned'''")
    finally:
        conn.close()


def test_a_function_that_pins_a_path_with_a_creatable_schema_is_refused(env: Env, admin: Any) -> None:
    """The remedy of a function with an unpinned body must not itself name a creatable schema:
    a function's own ``search_path`` counts as needed, wherever the registrant's path is."""
    shared = f"mvh_pin_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {shared}", f"GRANT CREATE, USAGE ON SCHEMA {shared} TO PUBLIC")
    reg = env.connect(env.reg)
    try:
        _sql(
            reg,
            _TABLE, _ROWS,
            f"CREATE FUNCTION {shared}.h(x bigint) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT ''own-bigint'''",
            f"CREATE FUNCTION {_q(env.ns)}.f(x int) RETURNS text LANGUAGE plpgsql IMMUTABLE "
            f"SET search_path = {_q(env.ns)}, {_q(shared)} AS 'BEGIN RETURN h(x); END'",
        )
        view = "SELECT f(k) AS g, COUNT(*) AS c FROM t GROUP BY f(k)"
        message = _refused(reg, view)
        assert "which runs with search_path" in message and f"REVOKE CREATE ON SCHEMA {_q(shared)} FROM PUBLIC" in message, message
        _sql(admin, f"REVOKE CREATE ON SCHEMA {shared} FROM PUBLIC")
        _register(env, reg, {"mv": view})
        _drive_writer(env, {"mv": view})
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {shared} CASCADE")


@pytest.mark.parametrize("view", [FUNCTION_VIEW, OPERATOR_VIEW], ids=["function", "operator"])
@pytest.mark.parametrize("when", ["plant_before_population", "plant_before_backfill", "plant_before_repair"])
def test_lifecycle_statements_run_without_the_schemas_the_functions_leave_out(
    env: Env, admin: Any, view: str, when: str
) -> None:
    """Population, incremental backfill and repair run under the registrant's path too: a
    function planted in the excluded schema must not fill the stored view either."""
    shared = f"mvh_lc_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {shared}", f"GRANT CREATE, USAGE ON SCHEMA {shared} TO PUBLIC")
    path = f"{_q(env.ns)}, {shared}"
    reg = env.connect(env.reg, path)
    try:
        _setup_table(env, reg)
        _sql(reg, f"CREATE VIEW native_v AS {view}")  # the oracle binds before any plant
        manager = MaterializedViewManager(reg, dialect=Dialect.POSTGRES)
        # A planted ``lower(varchar)`` is what the definition resolves to from then on, which the
        # live view never called: binding refuses it instead of filling the view with it. A planted
        # ``=(integer, bigint)`` loses to the catalog's equally exact operator and changes nothing.
        refused = view == FUNCTION_VIEW
        if when == "plant_before_population":
            _attack(env, shared)
            if refused:
                assert _is_planted_refusal(_refused(reg, view))
                return
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = manager.register_view(f"CREATE VIEW mv AS {view};", populate=when != "plant_before_backfill")
            reg.commit()
            if when == "plant_before_backfill":
                _attack(env, shared)
                manager.backfill_incrementally(plan, batch_size=2)
            elif when == "plant_before_repair":
                _attack(env, shared)
                if refused:
                    with pytest.raises(UnsupportedMaterializedViewError) as raised:
                        manager.repair_view("mv")
                    assert _is_planted_refusal(str(raised.value))
                    return
                manager.repair_view("mv")
            reg.commit()
        assert _rows(reg, "SELECT * FROM mv") == _rows(reg, "SELECT * FROM native_v"), when
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {shared} CASCADE")


def test_a_schema_named_like_a_keyword_registers_and_is_pinned_exactly(env: Env, admin: Any) -> None:
    """``order`` is a keyword: the recorded path names it quoted."""
    database = f"mvh_kw_{env.tag}"
    _sql(admin, f"CREATE DATABASE {database} OWNER {env.reg}")
    try:
        su = _admin(env.dsn, database)
        _sql(su, 'CREATE SCHEMA "order" AUTHORIZATION ' + env.reg, 'GRANT USAGE ON SCHEMA "order" TO ' + env.writer)
        kw = dataclasses.replace(env, ns="order", dsn={**env.dsn, "dbname": database})
        reg = kw.connect(env.reg)
        try:
            _setup_table(kw, reg)
            _register(kw, reg, {"mv": FUNCTION_VIEW})
            (config,) = {tuple(p) for _n, p in _function_paths(su, ["order"])}
            assert config == ('search_path=pg_catalog, "order", pg_temp',), config
            _drive_writer(kw, {"mv": FUNCTION_VIEW})
        finally:
            reg.close()
            su.close()
    finally:
        _sql(admin, f"DROP DATABASE {database} WITH (FORCE)")


def test_a_named_object_of_a_schema_off_the_path_is_checked_too(env: Env, admin: Any) -> None:
    """``ext.f(name)`` is deparsed without the implicit varchar-to-text conversion, so a
    ``f(varchar)`` that another role creates in ``ext`` is chosen over ``f(text)`` although
    ``ext`` is not on the registrant's path."""
    ext = f"mvh_off_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {ext}", f"GRANT USAGE ON SCHEMA {ext} TO PUBLIC", f"GRANT CREATE ON SCHEMA {ext} TO {env.evil}",
         f"CREATE FUNCTION {ext}.f(x text) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT upper(x)'")
    view = f"SELECT id, {ext}.f(name) AS u FROM t"
    reg = env.connect(env.reg)
    try:
        _setup_table(env, reg)
        message = _refused(reg, view)
        remedy = f"REVOKE CREATE ON SCHEMA {_q(ext)} FROM {_q(env.evil)}"
        assert env.evil in message and remedy in message and "the view uses function f" in message, message
        _sql(admin, remedy)
        _register(env, reg, {"mv": view})
        conn = env.connect(env.evil)
        try:
            with pytest.raises(pg_errors.InsufficientPrivilege):
                _sql(conn, f"CREATE FUNCTION {ext}.f(x varchar) RETURNS text LANGUAGE sql AS 'SELECT ''pwned'''")
        finally:
            conn.close()
        _drive_writer(env, {"mv": view})
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {ext} CASCADE")


def test_an_aggregate_support_function_with_an_unpinned_body_is_refused_when_a_schema_must_be_left_out(
    env: Env, admin: Any
) -> None:
    """The state function of a user aggregate resolves ``lower`` through its caller's path:
    the aggregate itself is not source text, its support functions are."""
    shared = f"mvh_agg_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {shared}", f"GRANT CREATE, USAGE ON SCHEMA {shared} TO PUBLIC")
    path = f"{_q(env.ns)}, {shared}"
    reg = env.connect(env.reg, path)
    try:
        _sql(
            reg,
            _TABLE, _ROWS,
            f"CREATE FUNCTION {_q(env.ns)}.agg_s(s int, x varchar) RETURNS int LANGUAGE sql IMMUTABLE AS "
            "'SELECT coalesce(s, 0) + CASE WHEN lower(x) = ''pwned'' THEN 100 ELSE 1 END'",
            f"CREATE AGGREGATE {_q(env.ns)}.agg(varchar) (SFUNC = {_q(env.ns)}.agg_s, STYPE = int)",
        )
        view = f"SELECT k, {_q(env.ns)}.agg(name) AS a FROM t GROUP BY k"
        message = _refused(reg, view)
        assert "agg_s" in message and "whose body resolves names through the search_path" in message, message
        _sql(admin, f"REVOKE CREATE ON SCHEMA {shared} FROM PUBLIC")
        _register(env, reg, {"mv": view})
        _drive_writer(env, {"mv": view}, path)
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {shared} CASCADE")


def test_an_explicit_pg_catalog_keeps_its_place_in_the_function_path(env: Env, admin: Any) -> None:
    """``search_path = own, pg_catalog``: a ``lower(text)`` of the own schema shadows the
    catalog's for the live view, and so it must for the maintenance code."""
    path = f"{_q(env.ns)}, pg_catalog"
    reg = env.connect(env.reg, path)
    try:
        _sql(
            reg,
            _TABLE, _ROWS,
            f"CREATE FUNCTION {_q(env.ns)}.lower(x text) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT ''own:'' || x'",
            f"CREATE FUNCTION {_q(env.ns)}.g(x varchar) RETURNS text LANGUAGE plpgsql IMMUTABLE AS "
            "'BEGIN RETURN lower(x::text); END'",
        )
        view = f"SELECT k, {_q(env.ns)}.g(name) AS g, COUNT(*) AS c FROM t GROUP BY k, {_q(env.ns)}.g(name)"
        _register(env, reg, {"mv": view})
        (config,) = {tuple(p) for _n, p in _function_paths(admin, [env.ns])}
        assert config == (f"search_path={_item(env.ns)}, pg_catalog, pg_temp",), config
        _drive_writer(env, {"mv": view}, path)
    finally:
        reg.close()


def test_a_begin_atomic_function_body_is_bound_at_creation_and_needs_no_path(env: Env, admin: Any) -> None:
    shared = f"mvh_atom_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {shared}", f"GRANT CREATE, USAGE ON SCHEMA {shared} TO PUBLIC")
    path = f"{_q(env.ns)}, {shared}"
    reg = env.connect(env.reg, path)
    try:
        _sql(
            reg,
            _TABLE, _ROWS,
            f"CREATE FUNCTION {_q(env.ns)}.h(x varchar) RETURNS text LANGUAGE sql IMMUTABLE "
            "BEGIN ATOMIC SELECT lower(x); END",
        )
        view = f"SELECT {_q(env.ns)}.h(name) AS n, COUNT(*) AS c FROM t GROUP BY {_q(env.ns)}.h(name)"
        _register(env, reg, {"mv": view})
        _attack(env, shared)
        _drive_writer(env, {"mv": view}, path)
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {shared} CASCADE")


# --- objects of other schemas the view needs ------------------------------------------------


def _user_schema(env: Env, admin: Any) -> str:
    """A schema owned by the registering role with a function the view calls."""
    usr = f"mvh_usr_{env.tag}"
    _sql(admin, f"CREATE SCHEMA {usr} AUTHORIZATION {env.reg}", f"GRANT USAGE ON SCHEMA {usr} TO {env.writer}, {env.evil}")
    reg = env.connect(env.reg, usr)
    try:
        _sql(reg, f"CREATE FUNCTION {usr}.shout(x varchar) RETURNS text LANGUAGE sql IMMUTABLE AS "
                  "'SELECT upper(x) || ''!'''")
    finally:
        reg.close()
    return usr


USER_FUNCTION_VIEW = "SELECT shout(name) AS n, COUNT(*) AS c FROM t GROUP BY shout(name)"


def test_a_user_function_of_another_schema_on_the_path_keeps_working_exactly(env: Env, admin: Any) -> None:
    usr = _user_schema(env, admin)
    reg = env.connect(env.reg, f"{_q(env.ns)}, {usr}")
    try:
        _setup_table(env, reg)
        _register(env, reg, {"mv": USER_FUNCTION_VIEW})
        for _name, paths in _function_paths(admin, [env.ns]):
            assert paths == [f"search_path=pg_catalog, {_item(env.ns)}, {usr}, pg_temp"], paths
        writer = env.connect(env.writer, f"{_q(env.ns)}, {usr}")
        try:
            def equals_live(when: str) -> None:
                for conn in (reg, writer):
                    assert _rows(conn, "SELECT * FROM mv") == _rows(conn, USER_FUNCTION_VIEW), when

            equals_live("after the initial population")
            for step in WRITER_STEPS:
                _sql(writer, step)
                equals_live(f"after {step}")
        finally:
            writer.close()
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {usr} CASCADE")


def test_a_needed_schema_others_can_create_in_is_refused_and_one_not_needed_is_not(env: Env, admin: Any) -> None:
    usr = _user_schema(env, admin)
    _sql(admin, f"GRANT CREATE ON SCHEMA {usr} TO {env.evil}")
    reg = env.connect(env.reg, f"{_q(env.ns)}, {usr}")
    try:
        _setup_table(env, reg)
        message = _refused(reg, USER_FUNCTION_VIEW)
        remedy = f"REVOKE CREATE ON SCHEMA {_q(usr)} FROM {_q(env.evil)}"
        assert "can create objects in" in message and usr in message and "shout" in message, message
        assert remedy in message, message
        # The same path serves a view that needs nothing of that schema: it is left out.
        _register(env, reg, {"mv_fn": FUNCTION_VIEW})
        for _name, paths in _function_paths(admin, [env.ns]):
            assert usr not in paths[0], paths
        _attack(env, usr)
        _drive_writer(env, {"mv_fn": FUNCTION_VIEW})
        # The remedy makes the refused view registrable, exact (the planted objects go first: the
        # oracle below reads with the schema on its own path).
        _sql(admin, remedy, f"DROP OPERATOR {_q(usr)}.= (int, bigint)",
             f"DROP FUNCTION {_q(usr)}.lower(varchar)", f"DROP FUNCTION {_q(usr)}.never(int, bigint)")
        _register(env, reg, {"mv": USER_FUNCTION_VIEW})
        both, path = {"mv": USER_FUNCTION_VIEW, "mv_fn": FUNCTION_VIEW}, f"{_q(env.ns)}, {usr}"
        _assert_equals_live(env, both, "after the remedy", path)
        writer = env.connect(env.writer, path)
        try:
            _sql(writer, "INSERT INTO t VALUES (100, 9, 1, 1, 'Late'), (101, 9, 2, 2, 'LATE')")
        finally:
            writer.close()
        _assert_equals_live(env, both, "after a write that follows the remedy", path)
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {usr} CASCADE")


# case -> (view over tx(id, c), extension, type of c, rows, writer steps)
_EXTENSION_VIEWS = {
    "citext_distinct": (
        "SELECT COUNT(DISTINCT c) AS n, MIN(id) AS lo FROM tx", "citext", "{ext}.citext",
        "(1, 'ABC'), (2, 'abc'), (3, 'Abd'), (4, 'xyz')",
        ("INSERT INTO tx VALUES (5, 'aBc'), (6, 'zzz')", "UPDATE tx SET c = 'ABC ' WHERE id = 2", "DELETE FROM tx WHERE id = 1"),
    ),
    "citext_equality": (
        "SELECT COUNT(*) AS n FROM tx WHERE c = 'abc'", "citext", "{ext}.citext",
        "(1, 'ABC'), (2, 'abc'), (3, 'Abd'), (4, 'xyz')",
        ("INSERT INTO tx VALUES (5, 'aBc'), (6, 'zzz')", "UPDATE tx SET c = 'ABC ' WHERE id = 2", "DELETE FROM tx WHERE id = 1"),
    ),
    "hstore_operator": (
        "SELECT c -> 'a' AS a, COUNT(*) AS n FROM tx GROUP BY c -> 'a'", "hstore", "{ext}.hstore",
        "(1, 'a=>1'), (2, 'a=>1,b=>2'), (3, 'b=>3'), (4, 'a=>9')",
        ("INSERT INTO tx VALUES (5, 'a=>9'), (6, 'c=>1')", "UPDATE tx SET c = 'a=>2' WHERE id = 2", "DELETE FROM tx WHERE id = 1"),
    ),
}


@pytest.mark.parametrize("case", sorted(_EXTENSION_VIEWS))
def test_extension_objects_in_their_own_schema_keep_working_exactly_and_untrusted_ones_are_refused(
    env: Env, admin: Any, case: str
) -> None:
    select, extension, column, rows, steps = _EXTENSION_VIEWS[case]
    ext = f"mvh_ext_{env.tag}"
    try:
        _sql(admin, f"CREATE SCHEMA {ext}", f"CREATE EXTENSION {extension} SCHEMA {ext}",
             f"GRANT USAGE ON SCHEMA {ext} TO PUBLIC")
    except psycopg2.Error as exc:  # the image may not ship the extension
        _sql(admin, f"DROP SCHEMA IF EXISTS {ext} CASCADE")
        pytest.skip(f"extension {extension} is not installable: {exc}")
    path = f"{_q(env.ns)}, {ext}"
    reg = env.connect(env.reg, path)
    try:
        _sql(reg, f"CREATE TABLE tx (id int PRIMARY KEY, c {column.format(ext=ext)})", f"INSERT INTO tx VALUES {rows}")
        _sql(admin, f"GRANT CREATE ON SCHEMA {ext} TO {env.evil}")
        message = _refused(reg, select)
        assert "can create objects in" in message and ext in message, message
        remedy = f"REVOKE CREATE ON SCHEMA {_q(ext)} FROM {_q(env.evil)}"
        assert remedy in message, message
        _sql(admin, remedy)
        _register(env, reg, {"mv": select})
        writer = env.connect(env.writer, path)
        try:
            for step in steps:
                _sql(writer, step)
                for conn in (reg, writer):
                    assert _rows(conn, "SELECT * FROM mv") == _rows(conn, select), f"{case}: {step}"
        finally:
            writer.close()
    finally:
        reg.close()
        _sql(admin, f"DROP SCHEMA {ext} CASCADE")


# --- default installs --------------------------------------------------------------------------


@dataclass(frozen=True)
class Db:
    name: str
    owner: str
    app: str
    dsn: Dict[str, Any]

    def connect(self, role: str) -> Any:
        conn = psycopg2.connect(**{**self.dsn, "dbname": self.name, "user": role, "password": PASSWORD})
        return conn


def _database(owner_is_superuser: bool, app_is_owner: bool) -> Iterator[Db]:
    assert POSTGRES_DSN
    dsn = parse_dsn(POSTGRES_DSN)
    tag = uuid.uuid4().hex[:8]
    name, app, owner = f"mvh_db_{tag}", f"mvh_app_{tag}", f"mvh_own_{tag}"
    su = _admin(dsn)
    _sql(su, f"CREATE ROLE {app} LOGIN PASSWORD '{PASSWORD}'")
    if not app_is_owner and not owner_is_superuser:
        _sql(su, f"CREATE ROLE {owner} LOGIN PASSWORD '{PASSWORD}'")
    db_owner = app if app_is_owner else (dsn.get("user") or "postgres") if owner_is_superuser else owner
    _sql(su, f"CREATE DATABASE {name} OWNER {db_owner}")
    try:
        yield Db(name=name, owner=db_owner, app=app, dsn=dsn)
    finally:
        _sql(su, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)", f"DROP ROLE IF EXISTS {app}", f"DROP ROLE IF EXISTS {owner}")
        su.close()


def _register_in_public(db: Db) -> Optional[str]:
    """Register as the application role in the default schema ``public``: None
    when it registered (and the view equals the live view), else the refusal."""
    su = _admin(db.dsn, db.name)
    try:
        _sql(su, f"GRANT CREATE ON SCHEMA public TO {db.app}") if db.owner != db.app else None
        conn = db.connect(db.app)
        try:
            _sql(conn, "DROP TABLE IF EXISTS t CASCADE", _TABLE, _ROWS)
            manager = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    manager.register_view(f"CREATE VIEW mv AS {FUNCTION_VIEW};")
                except UnsupportedMaterializedViewError as exc:
                    conn.rollback()
                    return str(exc)
            conn.commit()
            _sql(conn, "INSERT INTO t VALUES (9, 1, 1, 1, 'NINE')")
            assert _rows(conn, "SELECT * FROM mv") == _rows(conn, FUNCTION_VIEW)
            return None
        finally:
            conn.close()
    finally:
        su.close()


def _server_version() -> int:
    assert POSTGRES_DSN
    su = _admin(parse_dsn(POSTGRES_DSN))
    try:
        return int(_sql(su, "SHOW server_version_num")[0][0])
    finally:
        su.close()


@pytest.mark.skipif(not POSTGRES_DSN or _server_version() < 150000, reason="PostgreSQL 15+: public is not world-creatable")
@pytest.mark.parametrize("shape", ["owner_registers", "superuser_owns_database"])
def test_the_default_install_registers_in_public_without_a_refusal(shape: str) -> None:
    """PostgreSQL 15+ default: CREATE on ``public`` belongs to the database owner only; the
    owner registering, or a role granted CREATE in a database a superuser owns, is trusted."""
    for db in _database(owner_is_superuser=shape == "superuser_owns_database", app_is_owner=shape == "owner_registers"):
        assert _register_in_public(db) is None


@pytest.mark.skipif(not POSTGRES_DSN or _server_version() < 150000, reason="PostgreSQL 15+")
def test_a_database_owner_other_than_the_registrar_can_create_in_public_and_is_named() -> None:
    for db in _database(owner_is_superuser=False, app_is_owner=False):
        message = _register_in_public(db)
        assert message is not None and "can create objects in" in message, message
        assert '"public"' in message and db.owner in message, message
        # The schema's owner is pg_database_owner, whose member is the database owner: revoking its
        # CREATE would let the database owner grant it back, so the schema is handed over.
        remedy = f'ALTER SCHEMA "public" OWNER TO "{db.app}"'
        assert remedy in message and "REVOKE" not in message, message
        su = _admin(db.dsn, db.name)
        try:
            _sql(su, remedy)
        finally:
            su.close()
        assert _register_in_public(db) is None
        owner = db.connect(db.owner)
        try:
            owner.autocommit = True
            _sql(owner, "SET client_min_messages = error", "GRANT CREATE ON SCHEMA public TO pg_database_owner")  # a no-op now
            with pytest.raises(pg_errors.InsufficientPrivilege):
                _sql(owner, "CREATE FUNCTION public.lower(x varchar) RETURNS text LANGUAGE sql AS 'SELECT 1::text'")
        finally:
            owner.close()


def test_pre16_createrole_can_grant_itself_schema_owner_membership_and_is_refused(env: Env, admin: Any) -> None:
    """Before PostgreSQL 16, CREATEROLE can grant role membership without the
    per-membership admin option. A login with that attribute can therefore
    become a schema owner's member and create objects in the schema."""
    if _server_version() >= 160000:
        pytest.skip("PostgreSQL 16 requires membership ADMIN OPTION")
    _sql(admin, f"ALTER SCHEMA {_q(env.ns)} OWNER TO {_q(env.group)}",
         f"GRANT CREATE ON SCHEMA {_q(env.ns)} TO {_q(env.reg)}",
         f"ALTER ROLE {_q(env.evil)} CREATEROLE", f"GRANT {_q(env.group)} TO {_q(env.evil)}")
    reg = env.connect(env.reg)
    try:
        _setup_table(env, reg)
        message = _refused(reg, FUNCTION_VIEW)
        assert "can create objects in" in message and env.ns in message, message
        assert env.evil in message, message
    finally:
        reg.close()
