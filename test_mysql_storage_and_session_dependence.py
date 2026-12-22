"""MySQL/MariaDB: what the storage engine and the writer's session settings do to a maintained view.

Oracle: the original ``SELECT`` on the same native state (the harness of
``test_native_bulk_statements``: exact values, scales and driver type codes).
Run with ``MYSQL_DSN`` (the product is read from the server).

* Storage. A base table that is not transactional (MyISAM, MEMORY, CSV, ARCHIVE, BLACKHOLE,
  Aria) keeps a row a ROLLBACK should remove, so the view maintained in the writer's transaction
  would differ from the live view: the registration is refused, with the ``ALTER TABLE ... ENGINE=InnoDB``
  remedy, which is registered and compared with the live view here. The tables matview creates are
  InnoDB whatever ``default_storage_engine`` says.
* Group keys. A key that is a boolean expression (``NOT x``, ``a OR b``) is embedded in the
  generated key text; its operator precedence must not leak into the surrounding ``IS NULL``.
* Session settings the generated triggers do not freeze (they freeze ``sql_mode`` and the character
  set and collation of their creator): ``lc_time_names`` (day and month names) and
  ``default_week_format`` (``WEEK(d)``) change what a call returns in the writer's session. A call
  they reach is refused (``NONDETERMINISTIC_EXPR``) unless written so they cannot, and each remedy is
  registered and compared with the live view while the writer's session differs.
* Stored functions. One declared ``NOT DETERMINISTIC`` has no single result a later read could be
  compared with: refused, whichever account registers (also one that cannot read the server-wide
  function catalogs).
* Registration shapes. Views whose text the generated code must carry (a ``SQL_BIG_RESULT`` hint, escaped
  literals, ``VALUES(t.col)``, a ``NULL`` group key) register and stay equal to the live view through DML.
"""

from __future__ import annotations

import os
import warnings
from typing import Any, Callable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import pytest

import test_native_bulk_statements as bulk
from matview import EngineLimitationError, MaterializedViewManager, UnsupportedMaterializedViewError
from test_native_bulk_statements import Env, Target, ViewDef, _params, _relation

make_env = bulk.make_env  # the shared environment fixture

MYSQL = _params(("mysql",))

_NON_TRANSACTIONAL = ("MyISAM", "MEMORY", "CSV", "ARCHIVE", "BLACKHOLE", "Aria")


def _supported_engines(env: Env) -> List[str]:
    cur = env.conn.cursor()
    cur.execute("SELECT ENGINE FROM information_schema.ENGINES WHERE SUPPORT IN ('YES', 'DEFAULT')")
    out = [str(r[0]).lower() for r in cur.fetchall()]
    env.conn.commit()
    return out


def _all_cases(env: Env, views: Sequence[ViewDef]) -> None:
    for vd in views:
        env.register(vd)


def _rows(env: Env, sql: str, conn: Any = None) -> Any:
    cur = (conn or env.conn).cursor()
    cur.execute(sql)
    out = cur.fetchall()
    (conn or env.conn).commit()
    return out


# ---------------------------------------------------------------------------
# Storage engine of the base tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("engine", _NON_TRANSACTIONAL)
def test_non_transactional_base_table_is_refused_and_its_remedy_is_exact(make_env, target: Target, engine: str) -> None:
    # CSV allows no key and no NULL; ARCHIVE and BLACKHOLE are as plain; one table shape serves all.
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL) ENGINE=InnoDB",
    ])
    if engine.lower() not in _supported_engines(env):
        pytest.skip(f"{engine} is not available on this server")
    env.execute(f"CREATE TABLE t (id INT NOT NULL, g INT NOT NULL, v INT NOT NULL) ENGINE={engine}")
    env.commit()
    select = "SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g"
    vd = ViewDef("v_t", select)
    with pytest.raises(UnsupportedMaterializedViewError) as refused:
        env.register(vd)
    text = str(refused.value)
    assert f"{env.ns}.t" in text and engine.lower() in text.lower(), text
    assert "ROLLBACK" in text and "ALTER TABLE" in text and "ENGINE=InnoDB" in text, text
    # Nothing was installed.
    assert _rows(env, "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                      "AND TABLE_NAME LIKE '\\_\\_matview\\_store%'") == ((0,),)
    # The remedy, run as written, registers the view and keeps it equal to the live view.
    env.execute("ALTER TABLE t ENGINE=InnoDB")
    env.commit()
    env.views = [vd]
    env.register(vd)
    env.check("registered")
    env.execute("INSERT INTO t VALUES (1, 1, 10), (2, 1, 20), (3, 2, 30)")
    env.rollback()
    env.check("rolled back insert")
    env.execute("INSERT INTO t VALUES (1, 1, 10), (2, 1, 20), (3, 2, 30)")
    env.commit()
    env.check("insert")
    env.execute("UPDATE t SET g = 2 WHERE id = 1")
    env.rollback()
    env.check("rolled back update")
    env.execute("DELETE FROM t WHERE id = 3")
    env.commit()
    env.check("delete")


# ---------------------------------------------------------------------------
# Tables as the catalog describes them: INVISIBLE columns, VECTOR columns
# ---------------------------------------------------------------------------


_STAR_SHAPES = (
    "SELECT * FROM t",
    "SELECT DISTINCT * FROM t",
    "SELECT *, 1 AS one FROM t WHERE k > 0",
    "SELECT * FROM (SELECT * FROM t) d",
    "SELECT d.* FROM (SELECT * FROM t) d WHERE d.k > 0",
    "SELECT id, secret FROM t",
    "SELECT k, SUM(secret) AS s FROM t GROUP BY k",
)


@pytest.mark.parametrize("target", MYSQL)
def test_an_invisible_column_is_left_out_of_star_and_read_by_name(make_env, target: Target) -> None:
    """``SELECT *`` returns the visible columns only; the INVISIBLE one is still readable by name."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE t (id INT PRIMARY KEY, k INT NOT NULL, secret INT INVISIBLE)",
        # the underscores of a LIKE pattern are wildcards: "mv" at the third and fourth character is not a matview object
        "CREATE TABLE admv_t (id INT PRIMARY KEY, k INT, secret INT INVISIBLE)",
    ])
    env.execute("INSERT INTO admv_t (id, k, secret) VALUES (1, 1, 5)")
    env.execute("INSERT INTO t (id, k, secret) VALUES (1, 1, 5), (2, 1, 6)")
    env.commit()
    env.views = [ViewDef(f"v_inv{i}", select) for i, select in enumerate(_STAR_SHAPES)]
    env.views.append(ViewDef("v_inv_admv", "SELECT * FROM admv_t"))
    for vd in env.views:
        env.register(vd)
    env.check("registered")
    assert env.manager.check_schema_drift() == {vd.name: "ok" for vd in env.views}
    env.execute("INSERT INTO t (id, k, secret) VALUES (3, 2, 7), (4, 1, 8)")
    env.commit()
    env.check("insert")
    env.execute("UPDATE t SET secret = secret + 1, k = 2 WHERE id IN (1, 3)")
    env.rollback()
    env.check("rolled back update")
    env.execute("UPDATE t SET secret = secret + 1, k = 2 WHERE id IN (1, 3)")
    env.commit()
    env.check("update")
    env.execute("DELETE FROM t WHERE id = 2")
    env.commit()
    env.check("delete")


@pytest.mark.parametrize("target", MYSQL)
def test_the_catalog_queries_skip_matview_objects_only(make_env, target: Target) -> None:
    """The underscores of a LIKE pattern are wildcards: a table with "mv" as its third and fourth character
    (``admv_u``), or any other with its name matching ``__mv_%`` by position, is a base table like the others,
    for its columns, its unique index and its INVISIBLE column alike."""
    from matview.connectivity import _mysql_catalog_schemas, introspect_database_schemas

    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE admv_u (id INT PRIMARY KEY, k INT, secret INT INVISIBLE, UNIQUE KEY uk (k))",
        "CREATE TABLE __mv_mine (id INT PRIMARY KEY)",
    ])
    # through SQLAlchemy's reflection (the pymysql driver) and through the catalog queries alone (the drivers it does not wrap)
    for schemas in (
        introspect_database_schemas(env.conn, target.dialect),
        _mysql_catalog_schemas(env.conn.cursor(), "__matview_catalog", "__matview_"),
    ):
        table = schemas["admv_u"]
        assert [c.name for c in table.star_columns()] == ["id", "k"]
        assert [(i.name, i.unique, tuple(i.columns)) for i in table.indexes] == [("uk", True, ("k",))]
        assert "__mv_mine" not in schemas


@pytest.mark.parametrize("target", MYSQL)
def test_making_a_column_visible_or_invisible_is_drift_and_re_registering_is_exact(make_env, target: Target) -> None:
    """``SELECT *`` follows the columns' visibility: after ALTER the stored view has the wrong columns, which the
    drift check must say (never ``ok``); registering again is the remedy."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT INVISIBLE, c INT)",
    ])
    env.execute("INSERT INTO t (id, a, b, c) VALUES (1, 10, 100, 1), (2, 20, 200, 2)")
    env.commit()
    env.views = [ViewDef("v_vis", "SELECT * FROM t")]
    maria = env.product == "mariadb"
    for label, alter, restore in (
        ("b visible", "MODIFY b INT" if maria else "ALTER COLUMN b SET VISIBLE",
         "MODIFY b INT INVISIBLE" if maria else "ALTER COLUMN b SET INVISIBLE"),
        ("a invisible", "MODIFY a INT INVISIBLE" if maria else "ALTER COLUMN a SET INVISIBLE",
         "MODIFY a INT" if maria else "ALTER COLUMN a SET VISIBLE"),
    ):
        env.register(env.views[0])
        env.check(f"registered ({label})")
        assert env.manager.check_schema_drift() == {"v_vis": "ok"}
        env.execute(f"ALTER TABLE t {alter}")
        env.commit()
        assert env.manager.check_schema_drift() == {"v_vis": "drifted"}, label
        env.manager.drop_view("v_vis")
        env.commit()
        env.register(env.views[0])
        env.check(f"re-registered ({label})")
        assert env.manager.check_schema_drift() == {"v_vis": "ok"}
        env.manager.drop_view("v_vis")
        env.commit()
        env.execute(f"ALTER TABLE t {restore}")
        env.commit()


def _vec(env: Env, text: str) -> str:
    """A VECTOR value from its text form: the function is MySQL's or MariaDB's."""
    return f"{'VEC_FromText' if env.product == 'mariadb' else 'STRING_TO_VECTOR'}('{text}')"


@pytest.mark.parametrize("target", MYSQL)
def test_a_vector_column_is_described_by_the_catalog(make_env, target: Target) -> None:
    """SQLAlchemy cannot reflect a table with a ``VECTOR(n)`` column (a raw ``TypeError`` on MySQL); views that
    do not read it register and equal the live view, and one that reads it stores its exact bytes (the client
    cannot decode a VECTOR value as text, so that one is compared through HEX())."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[])
    try:
        env.execute("CREATE TABLE t (id INT PRIMARY KEY, k INT NOT NULL, vec VECTOR(3))")
    except Exception as exc:  # the type exists from MySQL 9.0 and MariaDB 11.7 only
        env.rollback()
        pytest.skip(f"VECTOR is not available on this server: {exc}")
    env.commit()
    env.execute(f"INSERT INTO t VALUES (1, 1, {_vec(env, '[1,2,3]')}), (2, 1, {_vec(env, '[4,5,6]')})")
    env.commit()
    env.views = [ViewDef("v_vec_id", "SELECT id, k FROM t"), ViewDef("v_vec_agg", "SELECT k, COUNT(*) AS n FROM t GROUP BY k")]
    for vd in env.views:
        env.register(vd)
    env.register(ViewDef("v_vec_raw", "SELECT id, vec FROM t"))

    def check(label: str) -> None:
        env.check(label)
        stored = _rows(env, "SELECT id, HEX(vec) FROM v_vec_raw ORDER BY id")
        live = _rows(env, "SELECT id, HEX(vec) FROM t ORDER BY id")
        assert stored == live, (label, stored, live)

    check("registered")
    assert env.manager.check_schema_drift() == {"v_vec_id": "ok", "v_vec_agg": "ok", "v_vec_raw": "ok"}
    env.execute(f"INSERT INTO t VALUES (3, 2, {_vec(env, '[7,8,9]')})")
    env.commit()
    check("insert")
    env.execute(f"UPDATE t SET vec = {_vec(env, '[0,0,1]')}, k = 2 WHERE id = 1")
    env.rollback()
    check("rolled back update")
    env.execute(f"UPDATE t SET vec = {_vec(env, '[0,0,1]')}, k = 2 WHERE id = 1")
    env.commit()
    check("update")
    env.execute("DELETE FROM t WHERE id = 2")
    env.commit()
    check("delete")


@pytest.mark.parametrize("target", MYSQL)
def test_a_table_altered_to_a_non_transactional_engine_is_invalid_until_it_is_innodb_again(
    make_env, target: Target
) -> None:
    """After the registration, ``ALTER TABLE .. ENGINE=<non-transactional>`` makes the maintained view
    unfaithful to a ROLLBACK (MariaDB keeps the row while the store loses it; MySQL refuses the write,
    GTID consistency): the drift check says ``invalid`` (never ``ok``), ``repair_view`` is refused with
    the ``ENGINE=InnoDB`` remedy, and once the remedy has run the view is repaired and equals the live view."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[])
    engines = [e for e in ("MyISAM", "MEMORY", "BLACKHOLE", "Aria") if e.lower() in _supported_engines(env)]
    assert engines, "MyISAM and MEMORY exist on every supported server"
    for engine in engines:
        env.execute(f"CREATE TABLE t_{engine} (id INT PRIMARY KEY, k INT NOT NULL, v INT NOT NULL) ENGINE=InnoDB")
        env.execute(f"INSERT INTO t_{engine} VALUES (1, 1, 10)")
    env.commit()
    env.views = [ViewDef(f"v_{e}", f"SELECT k, SUM(v) AS s, COUNT(*) AS n FROM t_{e} GROUP BY k") for e in engines]
    for vd in env.views:
        env.register(vd)
    assert env.manager.check_schema_drift() == {vd.name: "ok" for vd in env.views}
    altered = []
    for engine in engines:
        try:
            env.execute(f"ALTER TABLE t_{engine} ENGINE={engine}")
        except Exception:  # the engine cannot hold this table
            env.rollback()
            continue
        env.commit()
        altered.append(engine)
    assert altered, "no engine could hold the table"
    drift = env.manager.check_schema_drift()
    assert {e: drift[f"v_{e}"] for e in engines} == {e: ("invalid" if e in altered else "ok") for e in engines}
    for engine in altered:
        with pytest.raises(UnsupportedMaterializedViewError) as refused:
            env.manager.repair_view(f"v_{engine}")
        env.rollback()
        assert f"ALTER TABLE `{env.ns}`.`t_{engine}` ENGINE=InnoDB" in str(refused.value), str(refused.value)
        env.execute(f"ALTER TABLE t_{engine} ENGINE=InnoDB")
        env.commit()
    assert env.manager.check_schema_drift() == {vd.name: "ok" for vd in env.views}
    for engine in altered:
        assert env.manager.repair_view(f"v_{engine}") == {f"v_{engine}": "repaired"}
    env.check("repaired")
    for engine in altered:
        env.execute(f"INSERT INTO t_{engine} VALUES (2, 1, 5)")
    env.rollback()
    env.check("rolled back insert")
    for engine in altered:
        env.execute(f"INSERT INTO t_{engine} VALUES (2, 1, 5)")
    env.commit()
    env.check("insert")


_COLLATION_CONVERSIONS = (
    ("utf8mb4_0900_ai_ci", "utf8mb4_0900_as_cs"),  # a mix of the two is an error in a trigger (1267)
    ("utf8mb4_general_ci", "utf8mb4_bin"),  # writes keep working, the stored minimum is stale
    ("utf8mb4_unicode_ci", "utf8mb4_bin"),
)


@pytest.mark.parametrize("target", MYSQL)
def test_converting_a_column_collation_is_drift_never_ok_and_re_registering_is_exact(make_env, target: Target) -> None:
    """``ALTER TABLE .. CONVERT TO CHARACTER SET .. COLLATE ..`` changes what the live view computes (MIN, MAX,
    ordering and equality of text). The stored result predates it, so the drift check must say ``drifted``
    whether the writer's statements then fail (1267: the triggers mix two collations) or succeed. Re-registering
    (the remedy ``repair_view`` names) stores the result under the new collation, equal to the live view."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[])
    known = {r[0] for r in _rows(env, "SELECT COLLATION_NAME FROM information_schema.COLLATIONS")}
    cases = [(i, old, new) for i, (old, new) in enumerate(_COLLATION_CONVERSIONS) if {old, new} <= known]
    if not cases:
        pytest.skip("none of the collations is available on this server")
    for i, old, _ in cases:
        env.execute(f"CREATE TABLE t{i} (id INT PRIMARY KEY, g VARCHAR(10)) DEFAULT CHARSET utf8mb4 COLLATE {old}")
        env.execute(f"INSERT INTO t{i} VALUES (1, 'b'), (2, 'B'), (3, 'a'), (4, 'A')")
    env.commit()
    views = {i: ViewDef(f"v_coll{i}", f"SELECT MIN(g) AS lo, MAX(g) AS hi, COUNT(*) AS n FROM t{i}") for i, _, _ in cases}
    env.views = list(views.values())
    for vd in env.views:
        env.register(vd)
    env.check("registered")
    assert env.manager.check_schema_drift() == {vd.name: "ok" for vd in env.views}
    for i, _, new in cases:
        env.execute(f"ALTER TABLE t{i} CONVERT TO CHARACTER SET utf8mb4 COLLATE {new}")
    env.commit()
    assert env.manager.check_schema_drift() == {vd.name: "drifted" for vd in env.views}
    for i, _, _ in cases:
        for stmt in (f"INSERT INTO t{i} VALUES (5, 'c')", f"UPDATE t{i} SET g = 'Z' WHERE id = 1", f"DELETE FROM t{i} WHERE id = 3"):
            try:
                env.execute(stmt)
                env.commit()
            except Exception as exc:  # loud and clean: the statement is undone, nothing diverges
                env.rollback()
                assert getattr(exc, "args", (None,))[0] == 1267, exc
    assert env.manager.check_schema_drift() == {vd.name: "drifted" for vd in env.views}
    for vd in env.views:
        env.manager.drop_view(vd.name)
    env.commit()
    for vd in env.views:
        env.register(vd)
    env.check("re-registered")
    for i, _, _ in cases:
        env.execute(f"INSERT INTO t{i} VALUES (6, 'a')")
    env.commit()
    env.check("write after re-registration")
    assert env.manager.check_schema_drift() == {vd.name: "ok" for vd in env.views}


@pytest.mark.parametrize("target", MYSQL)
def test_only_the_tables_a_view_reads_decide(make_env, target: Target) -> None:
    """A MyISAM table the view does not read is irrelevant; one read through a nested view, a join or a
    subquery is refused, naming the table that is not InnoDB."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE inno (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL) ENGINE=InnoDB",
        "CREATE TABLE myi (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL) ENGINE=MyISAM",
        "CREATE VIEW nested AS SELECT g, v FROM myi",
    ])
    env.views = [ViewDef("v_ok", "SELECT g, COUNT(*) AS c FROM inno GROUP BY g")]
    env.register(env.views[0])
    env.execute("INSERT INTO inno VALUES (1, 1, 5)")
    env.rollback()
    env.check("unrelated MyISAM table")
    for name, select in (
        ("v_nested", "SELECT g, SUM(v) AS s FROM nested GROUP BY g"),
        ("v_join", "SELECT inno.g, SUM(myi.v) AS s FROM inno JOIN myi ON inno.g = myi.g GROUP BY inno.g"),
        ("v_sub", "SELECT g, COUNT(*) AS c FROM inno WHERE g IN (SELECT g FROM myi) GROUP BY g"),
    ):
        with pytest.raises(UnsupportedMaterializedViewError) as refused:
            env.register(ViewDef(name, select))
        assert f"{env.ns}.myi" in str(refused.value), (name, str(refused.value))


@pytest.mark.parametrize("target", MYSQL)
def test_cli_refuses_a_non_transactional_base_table(make_env, target: Target, capsys: pytest.CaptureFixture[str]) -> None:
    from matview.cli import main

    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL) ENGINE=MyISAM",
    ])
    p = urlparse(target.dsn)
    dsn = f"mysql://{p.username or 'root'}:{p.password or ''}@{p.hostname}:{p.port or 3306}/{env.ns}"
    rc = main(["--db", dsn, "--view", "CREATE VIEW v_cli AS SELECT g, COUNT(*) AS c FROM t GROUP BY g",
               "--apply", "--ignore-limitations"])
    err = capsys.readouterr().err
    assert rc != 0 and "MyISAM" in err and "ENGINE=InnoDB" in err, (rc, err)


@pytest.mark.parametrize("target", MYSQL)
def test_tables_matview_creates_are_innodb_whatever_the_default_engine(make_env, target: Target) -> None:
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT) ENGINE=InnoDB",
    ])
    # The manager (and its catalog) exist: only the views registered next see the session's default.
    env.execute("SET SESSION default_storage_engine = MyISAM")
    views = [
        ViewDef("v_sum", "SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g"),
        ViewDef("v_minmax", "SELECT g, MIN(v) AS lo, MAX(v) AS hi FROM t GROUP BY g"),
        ViewDef("v_distinct", "SELECT g, COUNT(DISTINCT v) AS d FROM t GROUP BY g"),
        ViewDef("v_proj", "SELECT id, v + 1 AS w FROM t"),
    ]
    env.views = views
    for vd in views:
        env.register(vd)
    engines = _rows(env, "SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                         "AND TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME <> 't'")
    assert engines and all(str(e).lower() == "innodb" for _, e in engines), engines
    # The stores take part in the writer's transaction: a rollback restores them.
    env.execute("SET SESSION default_storage_engine = DEFAULT")
    env.execute("INSERT INTO t VALUES (1, 1, 10), (2, 1, 20)")
    env.rollback()
    env.check("rolled back insert")
    env.execute("INSERT INTO t VALUES (1, 1, 10), (2, 1, 20)")
    env.commit()
    env.execute("UPDATE t SET v = v + 1")
    env.rollback()
    env.check("rolled back update")


# ---------------------------------------------------------------------------
# Boolean-valued group keys
# ---------------------------------------------------------------------------

# Keys whose expression binds looser than IS NULL (NOT, OR, AND, XOR, comparisons on a boolean).
_BOOLEAN_KEYS = {
    "not_bo": "NOT bo",
    "not_not": "NOT NOT bo",
    "not_cmp": "NOT (v > 1)",
    "not_gt": "NOT v > 1",
    "or_": "bo OR v",
    "and_": "bo AND v",
    "xor_": "bo XOR v",
    "or_not": "NOT bo OR v",
    "case_": "CASE WHEN v > 1 THEN NOT bo ELSE bo END",
    "isnull": "bo IS NULL",
    "between": "v BETWEEN 1 AND 2",
    "in_": "v IN (1, 3)",
    "like_": "tx LIKE 'a%'",
}
_BOOLEAN_ROWS = (
    "(1, 1, 1, 1, 'a'), (2, 1, 0, 2, 'b'), (3, 2, NULL, 3, NULL), (4, 2, 1, NULL, 'ab'), (5, 3, 0, 0, 'ba'), "
    "(6, 3, NULL, NULL, 'a')"
)
_BOOLEAN_DML = (
    "INSERT INTO t VALUES (10, 4, 0, 5, 'z'), (11, 4, NULL, 0, 'a'), (12, 4, 1, NULL, NULL)",
    "UPDATE t SET bo = NOT bo WHERE id IN (1, 4, 10)",
    "UPDATE t SET v = NULL WHERE id IN (2, 11)",
    "UPDATE t SET bo = NULL, v = 3 WHERE id = 5",
    "DELETE FROM t WHERE id IN (3, 12)",
    "UPDATE t SET g = g + 1",
)


@pytest.mark.parametrize("target", MYSQL)
def test_boolean_group_keys_stay_exact(make_env, target: Target) -> None:
    """On master ``NOT bo`` crashed the registration (duplicate key 'N') and ``bo OR v`` registered but gave
    one group two rows: ``NOT NEW.bo IS NULL`` is ``NOT (NEW.bo IS NULL)``."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, bo BOOLEAN, v INT, tx VARCHAR(10) COLLATE utf8mb4_bin) "
        "ENGINE=InnoDB",
    ])
    env.execute(f"INSERT INTO t VALUES {_BOOLEAN_ROWS}")
    env.commit()
    views = [
        ViewDef(f"v_{name}", f"SELECT {key} AS e, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY {key}")
        for name, key in _BOOLEAN_KEYS.items()
    ]
    env.views = views
    for vd in views:
        env.register(vd)  # exact incremental maintenance: never a raw error, never a refusal
    env.check("registered")
    for i, stmt in enumerate(_BOOLEAN_DML):
        env.execute(stmt)
        env.rollback()
        env.check(f"rolled back {i}")
        env.execute(stmt)
        env.commit()
        env.check(f"after {stmt}")


# ---------------------------------------------------------------------------
# Session settings the triggers do not freeze
# ---------------------------------------------------------------------------

_SESSION_SCHEMA = [
    "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, d DATE NOT NULL, fmt VARCHAR(20) NOT NULL) ENGINE=InnoDB",
]
_SESSION_ROWS = (
    "(1, 1, '2024-01-01', '%W'), (2, 1, '2023-01-01', '%M'), (3, 2, '2024-03-05', '%Y'), (4, 2, '2024-12-29', '%a'), "
    "(5, 3, '2021-01-03', '%b'), (6, 3, '2024-07-09', '%m')"
)
_SESSION_DML = (
    "INSERT INTO t VALUES (10, 4, '2024-02-29', '%Y'), (11, 4, '2024-12-31', '%W'), (12, 1, '2022-01-02', '%d')",
    "UPDATE t SET d = DATE_ADD(d, INTERVAL 3 DAY) WHERE id IN (1, 4, 10)",
    "UPDATE t SET g = g + 1 WHERE id IN (2, 5)",
    "DELETE FROM t WHERE id IN (3, 12)",
)

# Written so that lc_time_names and default_week_format cannot reach the value.
_PINNED = {
    "numeric_format": "SELECT id, DATE_FORMAT(d, '%Y-%m-%d %H:%i:%s %p %j %w %U %u %V %v %x %X %c %e %y %D %T %r %f %k %l %h') AS k FROM t",
    "escaped_percent": "SELECT id, DATE_FORMAT(d, '%%W %%M %Y') AS k FROM t",
    "week_mode": "SELECT id, WEEK(d, 3) AS a, WEEK(d, 0) AS b, WEEK(d, g) AS c FROM t",
    "week_siblings": "SELECT id, YEARWEEK(d) AS a, YEARWEEK(d, 3) AS b, WEEKOFYEAR(d) AS c FROM t",
    "numeric_parts": "SELECT id, DAYOFWEEK(d) AS a, WEEKDAY(d) AS b, MONTH(d) AS c, DAYOFYEAR(d) AS e, QUARTER(d) AS f FROM t",
    "time_format": "SELECT id, TIME_FORMAT(TIMESTAMP(d, '13:05:00'), '%p %h:%i') AS k FROM t",
    "key": "SELECT DATE_FORMAT(d, '%Y-%m') AS k, COUNT(*) AS c FROM t GROUP BY DATE_FORMAT(d, '%Y-%m')",
    "extract_other": "SELECT id, EXTRACT(YEAR FROM d) AS a, EXTRACT(MONTH FROM d) AS b FROM t",
}

# Reached by the setting: refused with NONDETERMINISTIC_EXPR, unless the caller accepts the limitation.
_REACHED = {
    "dayname": ("SELECT id, DAYNAME(d) AS k FROM t", "lc_time_names"),
    "monthname": ("SELECT id, MONTHNAME(d) AS k FROM t", "lc_time_names"),
    "dayname_key": ("SELECT DAYNAME(d) AS k, COUNT(*) AS c FROM t GROUP BY DAYNAME(d)", "lc_time_names"),
    "dayname_where": ("SELECT id FROM t WHERE DAYNAME(d) = 'Monday'", "lc_time_names"),
    "monthname_agg": ("SELECT g, MAX(MONTHNAME(d)) AS k FROM t GROUP BY g", "lc_time_names"),
    "format_w": ("SELECT id, DATE_FORMAT(d, '%W') AS k FROM t", "lc_time_names"),
    "format_m": ("SELECT id, DATE_FORMAT(d, '%Y %M') AS k FROM t", "lc_time_names"),
    "format_a": ("SELECT id, DATE_FORMAT(d, '%a, %d') AS k FROM t", "lc_time_names"),
    "format_b": ("SELECT id, DATE_FORMAT(d, '%b') AS k FROM t", "lc_time_names"),
    "format_column": ("SELECT id, DATE_FORMAT(d, fmt) AS k FROM t", "lc_time_names"),
    "week_default": ("SELECT id, WEEK(d) AS k FROM t", "default_week_format"),
    "week_key": ("SELECT WEEK(d) AS k, COUNT(*) AS c FROM t GROUP BY WEEK(d)", "default_week_format"),
    "extract_week": ("SELECT id, EXTRACT(WEEK FROM d) AS k FROM t", "default_week_format"),
}

# (original select, the remedy as the limitation's mitigation spells it, columns compared).
_DAYS = "ELT(WEEKDAY(d) + 1, 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')"
_MONTHS = (
    "ELT(MONTH(d), 'January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', "
    "'October', 'November', 'December')"
)
_REMEDIES = {
    "dayname": ("SELECT id, DAYNAME(d) AS k FROM t", f"SELECT id, {_DAYS} AS k FROM t"),
    "monthname": ("SELECT id, MONTHNAME(d) AS k FROM t", f"SELECT id, {_MONTHS} AS k FROM t"),
    "week_default": ("SELECT id, WEEK(d) AS k FROM t", "SELECT id, WEEK(d, 0) AS k FROM t"),
    "extract_week": ("SELECT id, EXTRACT(WEEK FROM d) AS k FROM t", "SELECT id, WEEK(d, 0) AS k FROM t"),
}


def _session_env(make_env, target: Target) -> Tuple[Env, Any]:
    env: Env = make_env(target, views=[], seed=False, schema_sql=_SESSION_SCHEMA)
    env.execute(f"INSERT INTO t VALUES {_SESSION_ROWS}")
    env.commit()
    writer = env.connect()
    cur = writer.cursor()
    # Settings the generated triggers do not freeze; the registering session keeps its defaults.
    cur.execute("SET SESSION lc_time_names = 'de_DE'")
    cur.execute("SET SESSION default_week_format = 3")
    return env, writer


@pytest.mark.parametrize("target", MYSQL)
def test_calls_the_session_settings_cannot_reach_stay_exact_under_another_writer(make_env, target: Target) -> None:
    env, writer = _session_env(make_env, target)
    views = [ViewDef(f"v_{name}", select) for name, select in _PINNED.items()]
    env.views = views
    for vd in views:
        plan = env.register(vd)
        assert "NONDETERMINISTIC_EXPR" not in env.limitation_codes[vd.name], (vd.name, plan.limitations)
    env.check("registered")
    for stmt in _SESSION_DML:
        env.execute(stmt, conn=writer)
        env.rollback(conn=writer)
        env.check(f"rolled back {stmt}")
        env.execute(stmt, conn=writer)
        env.commit(conn=writer)
        env.check(f"after {stmt}")


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("name", sorted(_REACHED))
def test_calls_the_session_settings_reach_are_refused(make_env, target: Target, name: str) -> None:
    select, setting = _REACHED[name]
    env: Env = make_env(target, views=[], seed=False, schema_sql=_SESSION_SCHEMA)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(EngineLimitationError) as refused:
            env.manager.register_view(f"CREATE VIEW v_{name} AS {select};", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
    env.conn.rollback()
    text = str(refused.value)
    assert "NONDETERMINISTIC_EXPR" in text and setting in text, text
    assert "Mitigation" in text, text


@pytest.mark.parametrize("target", MYSQL)
def test_a_locale_free_format_in_a_nested_view_stays_exact_under_another_writer(make_env, target: Target) -> None:
    """The nested view's text, as the server prints it, carries a character set introducer on the format."""
    env, writer = _session_env(make_env, target)
    env.execute("CREATE VIEW iv AS SELECT id, DATE_FORMAT(d, '%Y-%m %i') AS k FROM t")
    vd = ViewDef("v_nested", "SELECT id, k FROM iv")
    env.views = [vd]
    plan = env.register(vd, ignore_limitations=False, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
    assert "NONDETERMINISTIC_EXPR" not in env.limitation_codes[vd.name], plan.limitations
    env.check("registered")
    for stmt in _SESSION_DML:
        env.execute(stmt, conn=writer)
        env.commit(conn=writer)
        env.check(f"after {stmt}")


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("name", sorted(_REMEDIES))
def test_the_remedies_are_registered_and_equal_the_original_under_another_writer(make_env, target: Target, name: str) -> None:
    original, remedy = _REMEDIES[name]
    env, writer = _session_env(make_env, target)
    vd = ViewDef(f"v_{name}", remedy)
    env.views = [vd]
    env.register(vd)
    cur = env.conn.cursor()

    def same(label: str) -> None:
        mv_cols, mv_rows = _relation(cur, f"SELECT * FROM v_{name}")
        or_cols, or_rows = _relation(cur, original)
        env.conn.commit()
        assert [c[0] for c in mv_cols] == [c[0] for c in or_cols], (label, mv_cols, or_cols)
        assert mv_rows == or_rows, (label, mv_rows - or_rows, or_rows - mv_rows)

    same("registered")
    for stmt in _SESSION_DML:
        env.execute(stmt, conn=writer)
        env.commit(conn=writer)
        same(f"after {stmt}")


@pytest.mark.parametrize("target", MYSQL)
def test_a_reached_call_is_accepted_only_by_naming_the_limitation(make_env, target: Target) -> None:
    """The limitation is the owner's to accept, by its code; the global ``ignore_limitations`` is not used."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=_SESSION_SCHEMA)
    vd = ViewDef("v_accept", "SELECT id, DAYNAME(d) AS k FROM t")
    env.views = [vd]
    plan = env.register(vd, ignore_limitations=False, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER", "NONDETERMINISTIC_EXPR"])
    assert "NONDETERMINISTIC_EXPR" in {lim.code for lim in plan.limitations}


# ---------------------------------------------------------------------------
# Registration shapes
# ---------------------------------------------------------------------------

_SHAPE_SCHEMA = [
    "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT, s VARCHAR(20), ts TIMESTAMP NULL) ENGINE=InnoDB",
]
_SHAPE_SEED = (
    "INSERT INTO t VALUES (1, 1, 5, 'it''s', NULL), (2, 2, 6, 'a\\\\b', '2024-01-01 00:00:00'), "
    "(3, 2, 7, NULL, NULL), (4, NULL, 8, 'q', NULL)"
)
_SHAPE_DML = (
    "INSERT INTO t VALUES (5, 1, 9, 'it''s', '2024-06-01 12:00:00'), (6, NULL, NULL, NULL, NULL)",
    "UPDATE t SET g = 3, s = 'z' WHERE id = 1",
    "UPDATE t SET x = x + 1 WHERE g = 2",
    "DELETE FROM t WHERE id IN (2, 5)",
    "DELETE FROM t",
)


def _register_and_exercise(make_env, target: Target, select: str, *, seed: bool = True, product: str = "") -> Env:
    """Register ``select`` (over rows that already exist when ``seed``), then compare it with the live view after
    every statement of a script that inserts, updates (key and non-key columns), deletes, rolls back and empties.
    ``product`` ("mysql" or "mariadb") skips the case on the other server."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=_SHAPE_SCHEMA)
    if product and env.product != product:
        pytest.skip(f"a {product} case, run on {env.product}")
    if seed:
        env.execute(_SHAPE_SEED)
        env.commit()
    vd = ViewDef("v_shape", select)
    env.views = [vd]
    env.register(vd)
    env.check("registered")
    for i, sql in enumerate(_SHAPE_DML):
        env.execute(sql)
        env.rollback()
        env.check(f"rolled back: {sql}")
        env.execute(sql)
        env.commit()
        env.check(f"step {i}: {sql}")
    return env


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("select", [
    "SELECT g, MAX(x) AS a, MIN(id) AS m FROM t GROUP BY g, id",
    "select g, max(x) as a, min(id) as m from t group by g, id",
    "SELECT g, MIN(x) AS m, ROW_NUMBER() OVER (ORDER BY g) AS r FROM t GROUP BY g",
], ids=["max_min", "lowercase", "window"])
def test_a_query_synced_group_by_over_a_timestamp_table_carries_a_valid_big_result_hint(make_env, target: Target, select: str) -> None:
    """TODO.md (MySQL, seen while testing ``UNIX_TIMESTAMP(ts)``): the hint was spliced one character early
    (``SELEC SQL_BIG_RESULTT``), so every statement of the view failed with error 1064."""
    _register_and_exercise(make_env, target, select)


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("select", [
    r"SELECT id, 'a\'b' AS lit, 'x\\y' AS bs, s FROM t WHERE s <> 'it\'s' OR s IS NULL",
    r"SELECT g, COUNT(*) AS n, MAX(CONCAT(s, '\'')) AS m FROM t WHERE s <> 'a\\b' OR s IS NULL GROUP BY g",
    r"SELECT id, CASE WHEN s = 'it\'s' THEN 'q\'' ELSE 'a\\' END AS c FROM t",
], ids=["projection", "aggregate", "case"])
def test_a_backslash_escaped_literal_registers_and_is_maintained(make_env, target: Target, select: str) -> None:
    """TODO.md (MySQL: a backslash-escaped quote in a literal): some path read the text without the engine's
    escape rules (a raw sqlglot TokenError); fixed on master since 3d30451a, pinned here on both servers."""
    _register_and_exercise(make_env, target, select)


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("select", [
    "SELECT id, _utf8mb4'/* y */' AS c FROM t",
    "SELECT id, _latin1'abc' AS c, _utf8mb4'-- q' AS d, _binary'ab' AS e, s FROM t",
    "SELECT id, CONCAT(_utf8mb4'/*', s, _utf8mb4'*/') AS c FROM t",
], ids=["comment_text", "mixed", "concat"])
def test_a_character_set_introducer_literal_column_registers_and_is_maintained(make_env, target: Target, select: str) -> None:
    """TODO.md (MySQL ``_utf8mb4'..'`` column): the stored column was too narrow for the text and the population
    failed with DataError 1265; no longer reproduces on MySQL 8.4 and MariaDB 11.8, pinned here."""
    _register_and_exercise(make_env, target, select)


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("select, product", [
    ("SELECT g, COUNT(*) AS n FROM t GROUP BY g, NULL", ""),
    ("SELECT COUNT(*) AS n, MAX(x) AS m FROM t GROUP BY NULL", ""),
    ("SELECT g, COUNT(*) AS n, SUM(x) AS s FROM t GROUP BY g, TRUE", ""),
    ("SELECT g, COUNT(*) AS n FROM t WHERE x > 5 GROUP BY g, NULL, g", ""),
    # TRUE is a constant on MySQL (and FALSE a syntax-valid one); on MariaDB TRUE is select-list position 1 and
    # FALSE (position 0) is an error.
    ("SELECT g, COUNT(*) AS n FROM t GROUP BY FALSE, g", "mysql"),
    ("SELECT COUNT(*) AS n FROM t GROUP BY TRUE", "mysql"),
    ("SELECT x, COUNT(*) AS n FROM t GROUP BY TRUE", "mariadb"),
    ("SELECT x, g, COUNT(*) AS n FROM t GROUP BY g, TRUE", "mariadb"),
], ids=["g_null", "only_null", "g_true", "dup", "false_g", "true_mysql", "true_mariadb", "g_true_mariadb"])
def test_a_keyword_literal_group_key_is_not_read_as_a_column(make_env, target: Target, select: str, product: str) -> None:
    """TODO.md (grouping by a NULL column): the key text of the group read ``NULL``/``TRUE`` as a column name and
    quoted it, so the population failed with error 1054. A grouped query over no rows has no row, whatever the keys."""
    _register_and_exercise(make_env, target, select, product=product)


def _assert_equal_but_for_null_pseudo_type(env: Env, vd: ViewDef, null_columns: Sequence[str]) -> None:
    """The view equals the live view in names, values, multiplicities and result types, except that a column the
    live query declares as the literal NULL carries the server's NULL pseudo-type (6), which no stored column
    (or view column) can: there the type is not compared, and every value on both sides must be NULL."""
    cur = env.conn.cursor()
    mv_cols, mv_rows = bulk._relation(cur, f"SELECT * FROM {vd.name}")
    live_cols, live_rows = bulk._relation(cur, vd.select)
    env.commit()
    assert [n for n, _ in mv_cols] == [n for n, _ in live_cols]
    for (name, mv_type), (_, live_type) in zip(mv_cols, live_cols):
        assert name in null_columns or mv_type == live_type, (name, mv_type, live_type)
    positions = [i for i, (n, _) in enumerate(live_cols) if n in null_columns]
    for rows in (mv_rows, live_rows):
        assert all(row[i] == bulk._exact(None) for row in rows for i in positions), rows
    assert mv_rows == live_rows


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("select, null_columns", [
    ("SELECT NULL AS k, COUNT(*) AS n FROM t GROUP BY k", ("k",)),
    ("SELECT g, NULL AS k, SUM(x) AS s FROM t GROUP BY g, k", ("k",)),
    ("SELECT DISTINCT NULL AS k, g FROM t", ("k",)),
], ids=["only_key", "beside_g", "distinct"])
def test_a_null_group_key_registers_and_equals_the_live_view(make_env, target: Target, select: str, null_columns: Sequence[str]) -> None:
    """TODO.md (grouping by a NULL column): the store column of a NULL literal is zero-width (VARBINARY(0)), which
    the server cannot index, so the lookup index of the group key failed registration with error 1167."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=_SHAPE_SCHEMA)
    env.execute(_SHAPE_SEED)
    env.commit()
    vd = ViewDef("v_null_key", select)
    env.views = [vd]
    env.register(vd)
    _assert_equal_but_for_null_pseudo_type(env, vd, null_columns)
    for sql in _SHAPE_DML:
        env.execute(sql)
        env.rollback()
        _assert_equal_but_for_null_pseudo_type(env, vd, null_columns)
        env.execute(sql)
        env.commit()
        _assert_equal_but_for_null_pseudo_type(env, vd, null_columns)


# HAVING over a group key the view does not select: the store holds it in a hidden or aliased column, and the
# reader (a view over the store) filters on that column. Every engine reads the same planner rewrite, so SQLite
# runs it natively too; ``5`` is MySQL-invalid (it names a source column that is only inside the grouped
# expression).
_HAVING_SCHEMA = {
    "mysql": "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT, s VARCHAR(20)) ENGINE=InnoDB",
    "sqlite": "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, s TEXT)",
}
_HAVING_DML = (
    "INSERT INTO t VALUES (1, 1, 5, 'a'), (2, 2, 6, 'b'), (3, 2, 7, NULL), (4, NULL, 8, 'c'), (5, 3, 9, 'a'), (6, 3, NULL, NULL)",
    "INSERT INTO t VALUES (7, 1, 1, 'a'), (8, 4, 2, 'b')",
    "UPDATE t SET g = 3 WHERE id = 1",
    "UPDATE t SET g = NULL, x = 100 WHERE id IN (2, 5)",
    "UPDATE t SET g = g + 1",
    "DELETE FROM t WHERE id IN (3, 8)",
    "DELETE FROM t",
    "INSERT INTO t VALUES (9, 5, 1, 'z')",
)
_HAVING_VIEWS = [
    "SELECT COUNT(*) AS c FROM t GROUP BY g HAVING g > 1",
    "SELECT COUNT(*) AS c FROM t GROUP BY t.g HAVING t.g > 1",
    "SELECT COUNT(*) AS c FROM t GROUP BY g HAVING t.g > 1",
    "SELECT COUNT(*) AS c FROM t GROUP BY t.g HAVING g > 1",
    "SELECT COUNT(*) AS c, MAX(x) AS m FROM t GROUP BY g, s HAVING g > 1 AND s IS NOT NULL",
    "SELECT g AS key_g, COUNT(*) AS c FROM t GROUP BY g HAVING g > 1",
    "SELECT COUNT(*) AS c FROM t GROUP BY g HAVING g > 1 AND SUM(x) > 5",
    "SELECT COUNT(*) AS c FROM t GROUP BY g HAVING g IS NULL OR COUNT(*) > 1",
    "SELECT s, COUNT(*) AS c FROM t GROUP BY s, g HAVING g <> 3",
    # An aggregate whose alias is the name of a group key's source column: HAVING g is the key, COUNT(*) the count.
    "SELECT g AS k, COUNT(*) AS g FROM t GROUP BY g HAVING COUNT(*) > 1 OR g > 2",
    "SELECT g AS k, SUM(x) AS g FROM t GROUP BY g HAVING SUM(x) > 5",
    # An aggregate over the key's source column keeps that column as its own argument: only the key reference is
    # redirected to the store.
    "SELECT g AS k, COUNT(*) AS n FROM t GROUP BY g HAVING g > 0 AND SUM(g) > 2",
    # A reference differing from the key only in letter case is the key.
    "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING G > 1",
    "SELECT COUNT(*) AS c FROM t GROUP BY g HAVING G > 1",
]


@pytest.mark.parametrize("target", _params(("mysql", "sqlite")))
@pytest.mark.parametrize("select", _HAVING_VIEWS)
def test_having_on_a_group_key_the_view_does_not_select(make_env, target: Target, select: str) -> None:
    """TODO.md (HAVING on a column that is not selected): the reader filtered on the source column name, which the
    store does not have (error 1054 / no such column), so every read of the view failed."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_HAVING_SCHEMA[target.family]])
    vd = ViewDef("v_having", select)
    env.views = [vd]
    env.execute(_HAVING_DML[0])
    env.commit()
    env.register(vd)
    env.check("registered")
    for sql in _HAVING_DML[1:]:
        env.execute(sql)
        env.rollback()
        env.check(f"rolled back: {sql}")
        env.execute(sql)
        env.commit()
        env.check(sql)


@pytest.mark.parametrize("target", _params(("sqlite",)))
def test_having_on_an_expression_group_key_the_view_does_not_select(make_env, target: Target) -> None:
    """The same for a grouped expression (MySQL does not accept ``g`` inside it, SQLite does)."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_HAVING_SCHEMA["sqlite"]])
    vd = ViewDef("v_having_expr", "SELECT COUNT(*) AS c FROM t GROUP BY g + 1 HAVING g + 1 > 2")
    env.views = [vd]
    env.execute(_HAVING_DML[0])
    env.commit()
    env.register(vd)
    env.check("registered")
    for sql in _HAVING_DML[1:]:
        env.execute(sql)
        env.commit()
        env.check(sql)


# HAVING over a group key whose collation merges distinct values into one group. The group's stored key is one
# spelling, but MariaDB evaluates a HAVING without aggregates on each row of a top-level SELECT (and on the
# group's first row when the same query fills a table), so a predicate that tells the spellings apart cannot be
# reproduced there and is refused with a remedy. MySQL evaluates it on the group in every context and keeps the
# view. A predicate that only compares the key under its own collation gives one answer per group on both.
_COLLATED_KEY_SCHEMA = (
    "CREATE TABLE t (id INT PRIMARY KEY, cs VARCHAR(20) COLLATE utf8mb4_unicode_ci, "
    "d DECIMAL(10,2), b VARBINARY(10), f DOUBLE, x INT) ENGINE=InnoDB"
)
_COLLATED_KEY_DML = (
    "INSERT INTO t VALUES (1, 'a', 1.0, 'a', 0, 1), (2, 'A', 1.00, 'a ', -0e0, 2), (3, 'a ', 1.5, 'b', 1, 3), "
    "(4, 'b', NULL, NULL, NULL, 4)",
    "INSERT INTO t VALUES (5, 'B', 2.5, 'b', 1, 5), (6, 'a', 1.0, 'a', 0, 6)",
    "UPDATE t SET cs = 'A ' WHERE id = 1",
    "DELETE FROM t WHERE id IN (3, 5)",
    "DELETE FROM t",
    "INSERT INTO t VALUES (7, 'a ', 1, 'c', -0e0, 7)",
)
# (view, MariaDB refuses it)
_COLLATED_KEY_VIEWS = [
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY cs = 'a '", True),
    ("SELECT cs, COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY cs = 'a '", True),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING LENGTH(cs) > 1", True),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs LIKE 'a'", True),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs = 'a' COLLATE utf8mb4_bin", True),
    ("SELECT COUNT(*) AS n, SUM(x) AS sx FROM t GROUP BY cs HAVING BINARY cs = 'a ' AND SUM(x) > 2", True),
    # The HAVING names the key through its select alias, a group-by alias or position, or an alias of an expression.
    ("SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY c = 'a '", True),
    ("SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY c HAVING BINARY c = 'a '", True),
    ("SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY 1 HAVING LENGTH(c) > 1", True),
    ("SELECT cs AS C, COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY c = 'a '", True),
    ("SELECT LOWER(cs) AS lc, COUNT(*) AS n FROM t GROUP BY lc HAVING LENGTH(lc) > 1", True),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING n > 1 AND cs = 'a'", False),
    # An alias is read before a base column of the same name in HAVING: this ``cs`` is the integer x.
    ("SELECT x AS cs, COUNT(*) AS n FROM t GROUP BY x HAVING BINARY cs = 'a '", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs = 'a'", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs <> 'b' AND cs IS NOT NULL", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING 'a' = cs OR cs IN ('b', 'c') OR cs BETWEEN 'x' AND 'z'", False),
    ("SELECT COUNT(*) AS n, SUM(x) AS sx FROM t GROUP BY cs HAVING cs = 'a' AND SUM(x) > 2", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING COUNT(*) > 1 AND MAX(LENGTH(cs)) > 1", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY b HAVING b = 'a '", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY b HAVING LENGTH(b) = 1", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY d HAVING CAST(d AS CHAR) = '1.00'", False),
    ("SELECT COUNT(*) AS n FROM t GROUP BY f HAVING CAST(f AS CHAR) = '0'", False),
]


@pytest.mark.parametrize("target", _params(("mysql",)))
@pytest.mark.parametrize("select, mariadb_refuses", _COLLATED_KEY_VIEWS)
def test_having_on_a_collated_group_key_equals_the_live_view(
    make_env, target: Target, select: str, mariadb_refuses: bool
) -> None:
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_COLLATED_KEY_SCHEMA])
    vd = ViewDef("v_collated_having", select)
    env.views = [vd]
    env.execute(_COLLATED_KEY_DML[0])
    env.commit()
    if mariadb_refuses and env.product == "mariadb":
        with pytest.raises(UnsupportedMaterializedViewError) as refused:
            env.register(vd)
        assert "utf8mb4_nopad_bin" in str(refused.value)  # the remedy
        return
    env.register(vd)
    env.check("registered")
    for sql in _COLLATED_KEY_DML[1:]:
        env.execute(sql)
        env.rollback()
        env.check(f"rolled back: {sql}")
        env.execute(sql)
        env.commit()
        env.check(sql)




# ---------------------------------------------------------------------------
# Session settings the maintenance triggers pin: div_precision_increment, group_concat_max_len
# ---------------------------------------------------------------------------
#
# The triggers run in the writer's session. Both settings are frozen at registration (the stored column types
# derive from them), so each trigger sets the registering session's value for its statements and restores the
# writer's, also when a statement fails. The oracle is the original query in the registering session.


_DIVISION_VIEWS = (
    "SELECT id, v / 3 AS a FROM t",
    "SELECT g, AVG(v) AS a, COUNT(*) AS n FROM t GROUP BY g",
    "SELECT g, SUM(v / 7) AS s FROM t GROUP BY g",
    "SELECT g, SUM(v / 3) AS q FROM t GROUP BY g",
)


@pytest.mark.parametrize("target", MYSQL)
def test_division_scale_does_not_follow_the_writers_div_precision_increment(make_env, target: Target) -> None:
    """Writers with a smaller and a larger ``div_precision_increment`` than the registering session's (4)."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=["CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, KEY (g))"])
    env.execute("INSERT INTO t VALUES (1, 1, 5), (2, 2, 7)")
    env.commit()
    env.views = [ViewDef(f"v_div{i}", select) for i, select in enumerate(_DIVISION_VIEWS)]
    for vd in env.views:
        env.register(vd)
    env.check("registered")
    for scale, first_id in ((0, 10), (4, 30), (12, 20)):
        writer = env.connect()
        writer.cursor().execute(f"SET SESSION div_precision_increment = {scale}")
        a, b = first_id, first_id + 1
        for label, stmt, commit in (
            ("insert", f"INSERT INTO t VALUES ({a}, 1, 10), ({b}, 2, 1)", True),
            ("rolled back update", f"UPDATE t SET v = v + 1, g = 3 - g WHERE id IN (1, {a})", False),
            ("update", f"UPDATE t SET v = v + 1, g = 3 - g WHERE id IN (1, {a})", True),
            # The group of the row stays: the stored sum moves by the difference of two quotients, each at the
            # scale of its own division, not by the quotient of a difference.
            ("update of a row within its group", f"UPDATE t SET v = v + 1 WHERE id = {a}", True),
            ("update of several rows within their groups", "UPDATE t SET v = v * 2 + 1 WHERE id IN (1, 2)", True),
            ("delete", f"DELETE FROM t WHERE id = {b}", True),
        ):
            env.execute(stmt, conn=writer)
            env.commit(conn=writer) if commit else env.rollback(conn=writer)
            env.check(f"{label} by a writer with div_precision_increment = {scale}")
        # The trigger gave the writer's value back.
        assert _rows(env, "SELECT @@SESSION.div_precision_increment", conn=writer) == ((scale,),)


_QUOTIENT_VIEWS = (
    ViewDef("v_qsum", "SELECT g, SUM(v / 3) AS s, COUNT(*) AS n FROM t GROUP BY g"),
    ViewDef("v_qext", "SELECT g, MIN(v / 7) AS lo, MAX(v / 7) AS hi, COUNT(DISTINCT v / 7) AS dc FROM t GROUP BY g"),
    ViewDef("v_qcase", "SELECT g, SUM(CASE WHEN v > 2 THEN v / 3 END) AS c FROM t GROUP BY g"),
    ViewDef("v_qtie", "SELECT g, SUM(v / d) AS t, AVG(v / d) AS a FROM t GROUP BY g"),
    ViewDef("v_qrow", "SELECT g, SUM(v / 3) AS s FROM t GROUP BY g"),
    # DIV and MOD give values of their operands' scale: no digit beyond it, so they stay folded (and must be exact).
    ViewDef("v_qint", "SELECT g, SUM(v DIV 3) AS s, SUM(MOD(v, 3.7)) AS m, MAX(MOD(v, d)) AS x FROM t GROUP BY g"),
)
_QUOTIENT_TABLE = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT, d INT NOT NULL, KEY (g))"
# 1 / 20000 is exactly 0.00005: a tie when rounded to the scale of 4.
_QUOTIENT_STEPS = (
    ("three single-row inserts of 1", ("INSERT INTO t VALUES (10, 3, 1, 3)", "INSERT INTO t VALUES (11, 3, 1, 3)", "INSERT INTO t VALUES (12, 3, 1, 3)")),
    ("a tie quotient in a new group", ("INSERT INTO t VALUES (20, 4, 1, 20000)", "INSERT INTO t VALUES (21, 4, 1, 20000)")),
    ("an update within the group", ("UPDATE t SET v = 11 WHERE id = 1",)),
    ("a multi-row update within the groups", ("UPDATE t SET v = v + 1 WHERE g IN (1, 2)",)),
    ("an update between groups", ("UPDATE t SET g = 3 - g WHERE id IN (1, 3)",)),
    ("an update to and from NULL", ("UPDATE t SET v = CASE WHEN v IS NULL THEN 7 ELSE NULL END WHERE g = 2",)),
    ("a tie quotient moved", ("UPDATE t SET d = 20000, v = 1 WHERE id IN (2, 3)",)),
    ("a delete", ("DELETE FROM t WHERE id IN (10, 20)",)),
    ("a delete of the extremes", ("DELETE FROM t WHERE v = (SELECT m FROM (SELECT MAX(v) AS m FROM t) x)",)),
    ("a multi-row insert", ("INSERT INTO t VALUES (30, 1, 5, 3), (31, 1, 5, 3), (32, 2, 1, 20000), (33, 2, NULL, 3)",)),
)


def _check_quotient_steps(
    env: Env,
    steps: Sequence[Tuple[str, Tuple[str, ...]]] = _QUOTIENT_STEPS,
    reset: Sequence[str] = (),
    guard: Optional[Callable[[], None]] = None,
) -> None:
    """Every step rolled back and committed, from writers whose ``div_precision_increment`` is 0, 4 and 12, each
    compared with the live views. ``reset`` restores the other tables the steps write to; ``guard`` runs after
    every comparison (the oracle's plan must not have changed)."""
    check = env.check
    if guard is not None:
        def check(label: str) -> None:  # noqa: F811 - the comparison, then the guard
            env.check(label)
            guard()

    for scale in (0, 4, 12):
        for stmt in reset:
            env.execute(stmt)
        env.execute("DELETE FROM t")
        env.execute("INSERT INTO t VALUES (1, 1, 10, 3), (2, 1, 20, 3), (3, 2, NULL, 3), (4, 2, 5, 7)")
        env.commit()
        check(f"reset, before the writer of scale {scale}")
        writer = env.connect()
        writer.cursor().execute(f"SET SESSION div_precision_increment = {scale}")
        for label, stmts in steps:
            for stmt in stmts:
                env.execute(stmt, conn=writer)
            env.rollback(conn=writer)
            check(f"{label} rolled back, writer scale {scale}")
            for stmt in stmts:
                env.execute(stmt, conn=writer)
            env.commit(conn=writer)
            check(f"{label}, writer scale {scale}")


@pytest.mark.parametrize("target", MYSQL)
def test_aggregates_of_quotients_equal_the_live_view_after_every_kind_of_write(make_env, target: Target) -> None:
    """The engine keeps the digits of a quotient beyond its scale inside an expression, and (MySQL 8.4, MariaDB
    11.8; not 9.7) inside the aggregate, so no fold, extreme or distinct counter of rounded terms reproduces
    SUM, MIN, MAX, COUNT(DISTINCT) or AVG of a quotient: three rows of 1 / 3 sum to 1.0000 in the live view and to
    0.9999 as three rounded additions; 3.3333 - 10/3 + 11/3 is stored as 3.6666 where the live view says 3.6667.
    Every write kind, from writers whose ``div_precision_increment`` is 0, 4 and 12, rolled back and committed."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_QUOTIENT_TABLE])
    env.execute("INSERT INTO t VALUES (1, 1, 10, 3), (2, 1, 20, 3), (3, 2, NULL, 3), (4, 2, 5, 7)")
    env.commit()
    env.views = list(_QUOTIENT_VIEWS)
    for vd in env.views:
        env.register(vd)
    env.check("registered")
    _check_quotient_steps(env)


# The live view of a join that aggregates a quotient is itself plan-dependent: a streamed aggregate keeps the digits
# of a quotient beyond its scale, and an aggregate over a temporary table (a hash join builds one) rounds each
# quotient first (SUM over three rows of 1 / 3: 1.0000 against 0.9999, MySQL 8.4), and on tables this small the
# optimizer flips between the two with the data. The views therefore force the index lookup from the key's table, in
# key order, so that the live view and the refresh of it are one plan whatever the statistics say;
# ``_assert_the_oracle_streams`` fails loudly if a plan ever stops streaming.
_JOIN_QUOTIENT_VIEWS = (
    ViewDef("v_jsum", "SELECT u.k, SUM(t.v / 3) AS s, COUNT(*) AS n FROM u STRAIGHT_JOIN t FORCE INDEX (g) ON t.g = u.k GROUP BY u.k"),
    ViewDef(
        "v_jext",
        "SELECT u.k, MIN(t.v / 7) AS lo, MAX(t.v / 7) AS hi, COUNT(DISTINCT t.v / 7) AS dc "
        "FROM u STRAIGHT_JOIN t FORCE INDEX (g) ON t.g = u.k GROUP BY u.k",
    ),
    ViewDef("v_jtie", "SELECT u.k, SUM(t.v / t.d) AS q, AVG(t.v / t.d) AS a FROM u STRAIGHT_JOIN t FORCE INDEX (g) ON t.g = u.k GROUP BY u.k"),
    ViewDef(
        "v_jhav", "SELECT u.k, COUNT(*) AS n FROM u STRAIGHT_JOIN t FORCE INDEX (g) ON t.g = u.k GROUP BY u.k HAVING SUM(t.v / 3) > 2"
    ),
    ViewDef("v_jleft", "SELECT u.k, SUM(t.v / 3) AS s FROM u LEFT JOIN t FORCE INDEX (g) ON t.g = u.k GROUP BY u.k"),
    # no GROUP BY: the whole result is one group, which the full refresh recomputes
    ViewDef("v_jglobal", "SELECT SUM(t.v / 3) AS s, COUNT(*) AS n FROM u STRAIGHT_JOIN t FORCE INDEX (g) ON t.g = u.k"),
    # the same join with no quotient stays a join delta, and must stay exact beside the others
    ViewDef("v_jplain", "SELECT u.k, SUM(t.v) AS s, COUNT(*) AS n FROM t JOIN u ON u.k = t.g GROUP BY u.k"),
)


def _assert_the_oracle_streams(env: Env, batch: Sequence[ViewDef]) -> None:
    for vd in batch:
        if env.product == "mysql":
            plan = "\n".join(str(row[0]) for row in _rows(env, f"EXPLAIN FORMAT=TREE {vd.select}"))
        else:
            plan = "\n".join(" ".join(str(cell) for cell in row) for row in _rows(env, f"EXPLAIN {vd.select}"))
        assert "temporary" not in plan.lower(), (vd.name, plan)


_JOIN_QUOTIENT_STEPS = (
    *_QUOTIENT_STEPS,
    ("a row of the other table deleted", ("DELETE FROM u WHERE k = 2",)),
    ("a row of the other table inserted", ("INSERT INTO u VALUES (2, 20)", "INSERT INTO t VALUES (40, 2, 1, 3)")),
    ("a row of the other table re-keyed", ("UPDATE u SET k = 5 WHERE k = 1", "UPDATE t SET g = 5 WHERE id = 10")),
)


# The views are registered a few at a time: the server keeps a parse tree per trigger and opened table instance, so
# the memory of the writer grows with the square of the views of one table.
_JOIN_QUOTIENT_BATCHES = tuple(
    tuple(vd for vd in _JOIN_QUOTIENT_VIEWS if vd.name in names)
    for names in (("v_jsum", "v_jplain"), ("v_jext", "v_jtie"), ("v_jhav", "v_jleft"), ("v_jglobal",))
)


@pytest.mark.parametrize("batch", _JOIN_QUOTIENT_BATCHES, ids=lambda batch: "+".join(vd.name for vd in batch))
@pytest.mark.parametrize("target", MYSQL)
def test_aggregates_of_quotients_over_a_join_equal_the_live_view_after_every_kind_of_write(
    make_env, target: Target, batch: Tuple[ViewDef, ...]
) -> None:
    """The same, for views of several tables (join, comma join, LEFT JOIN, self-join, global): a join delta of
    rounded terms showed 0.9999 where the live view says 1.0000 after two inserts of (v=1, d=3) into a group
    holding (1, 3) (MySQL 8.4, MariaDB 11.8). The writes also reach the joined table."""
    env: Env = make_env(
        target, views=[], seed=False,
        schema_sql=["CREATE TABLE u (k INT PRIMARY KEY, label INT NOT NULL)", _QUOTIENT_TABLE],
    )
    env.execute("INSERT INTO u VALUES (1, 10), (2, 20), (3, 30), (4, 40)")
    env.commit()
    env.views = list(batch)
    for vd in env.views:
        env.register(vd)
    env.check("registered")
    _check_join_quotient_steps(env, batch)


def _check_join_quotient_steps(env: Env, batch: Sequence[ViewDef]) -> None:
    _check_quotient_steps(
        env, _JOIN_QUOTIENT_STEPS,
        reset=("DELETE FROM u", "INSERT INTO u VALUES (1, 10), (2, 20), (3, 30), (4, 40)"),
        guard=lambda: _assert_the_oracle_streams(env, [vd for vd in batch if vd.name != "v_jplain"]),
    )


@pytest.mark.parametrize("target", MYSQL)
def test_a_join_of_quotients_is_announced_as_the_full_refresh(make_env, target: Target) -> None:
    env: Env = make_env(
        target, views=[], seed=False,
        schema_sql=["CREATE TABLE u (k INT PRIMARY KEY, label INT NOT NULL)", _QUOTIENT_TABLE],
    )
    for vd in _JOIN_QUOTIENT_VIEWS:
        plan = env.register(vd)
        env.manager.drop_view(vd.name)  # one view of the table at a time: see _JOIN_QUOTIENT_BATCHES
        messages = [d.message for d in plan.strategy_diagnostics]
        refreshed = any(m.startswith("exact result required: falling back to strategy full refresh") for m in messages)
        assert refreshed == (vd.name != "v_jplain"), (vd.name, messages)
        assert (not refreshed) or any("quotient" in m for m in messages), (vd.name, messages)


_UNINDEXED_TABLE = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT, d INT NOT NULL)"


@pytest.mark.parametrize("target", MYSQL)
def test_aggregates_of_quotients_without_a_group_index_take_the_full_refresh_and_the_index_the_group_recompute(
    make_env, target: Target
) -> None:
    """Without an index on the group column the locking group recompute would share-lock the table: the view is
    refreshed in full (announced, with the index as the remedy), equal to the live view after every write; with
    the index it is registered again with the group recompute, equal as well."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_UNINDEXED_TABLE])
    env.execute("INSERT INTO t VALUES (1, 1, 10, 3), (2, 1, 20, 3), (3, 2, NULL, 3), (4, 2, 5, 7)")
    env.commit()
    env.views = list(_QUOTIENT_VIEWS)
    for vd in env.views:
        plan = env.register(vd)
        messages = [d.message for d in plan.strategy_diagnostics]
        if vd.name == "v_qint":  # DIV and MOD stay folded: no locking recompute, no fallback
            assert not [m for m in messages if "full refresh" in m], messages
            continue
        assert any(
            m.startswith("exact result required: falling back to strategy full refresh") and "CREATE INDEX ix_t_g ON t (g)" in m
            for m in messages
        ), (vd.name, messages)
    env.check("registered")
    _check_quotient_steps(env)
    for vd in env.views:
        env.manager.drop_view(vd.name)
    env.execute("CREATE INDEX ix_t_g ON t (g)")
    env.commit()
    for vd in env.views:
        messages = [d.message for d in env.register(vd).strategy_diagnostics]
        assert not [m for m in messages if "falling back to strategy full refresh" in m], (vd.name, messages)
    env.check("registered again, with the index")
    _check_quotient_steps(env)


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize("hinted", (True, False), ids=("index-hint", "unindexed-opt-in"))
def test_a_quotient_aggregate_whose_live_plan_rounds_is_refreshed_in_full_not_recomputed(
    make_env, target: Target, hinted: bool
) -> None:
    """The live GROUP BY aggregates through a temporary table, which rounds each quotient (three rows of 1 / 3 give
    0.9999), whenever the query hints ``IGNORE INDEX`` or the group column has no index; the per-group recompute
    streams (1.0000). Neither the hint nor the per-code deadlock opt-in may keep it."""
    if hinted:
        select = "SELECT g, SUM(v / 3) AS s, AVG(v / 3) AS a, COUNT(*) AS n FROM t IGNORE INDEX (g) GROUP BY g"
        accept: List[str] = []
        table = _QUOTIENT_TABLE
    else:
        select = "SELECT g, SUM(v / 3) AS s, AVG(v / 3) AS a, COUNT(*) AS n FROM t GROUP BY g"
        accept = ["MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX"]
        table = _UNINDEXED_TABLE
    env: Env = make_env(target, views=[], seed=False, schema_sql=[table])
    env.execute("INSERT INTO t VALUES (1, 1, 10, 3), (2, 1, 20, 3), (3, 2, NULL, 3), (4, 2, 5, 7)")
    env.commit()
    vd = ViewDef("v_rounds", select)
    env.views = [vd]
    messages = [d.message for d in env.register(vd, accept_limitations=accept).strategy_diagnostics]
    assert any(m.startswith("exact result required: falling back to strategy full refresh") for m in messages), messages
    env.check("registered")
    _check_quotient_steps(env)


@pytest.mark.parametrize("target", MYSQL)
def test_a_view_registered_under_simultaneous_assignment_is_maintained(make_env, target: Target) -> None:
    """MariaDB's SIMULTANEOUS_ASSIGNMENT forbids assigning a column twice in one UPDATE (error 4140), and the
    triggers run under the registering session's sql_mode: no maintenance statement may assign a column twice,
    for the aggregates of a quotient and the others alike."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_QUOTIENT_TABLE])
    if env.product != "mariadb":
        pytest.skip("SIMULTANEOUS_ASSIGNMENT is a MariaDB sql_mode")
    env.execute("INSERT INTO t VALUES (1, 1, 10, 3), (2, 1, 4, 3)")
    env.commit()
    env.execute("SET SESSION sql_mode = CONCAT(@@sql_mode, ',SIMULTANEOUS_ASSIGNMENT')")
    env.views = [_QUOTIENT_VIEWS[0], ViewDef("v_sa", "SELECT g, SUM(v) AS s, MIN(v) AS lo, AVG(v) AS a FROM t GROUP BY g")]
    for vd in env.views:
        env.register(vd)
    writer = env.connect()
    for stmt in ("UPDATE t SET v = 11 WHERE id = 1", "UPDATE t SET v = v + 1", "UPDATE t SET g = 2 WHERE id = 2", "DELETE FROM t WHERE id = 1"):
        env.execute(stmt, conn=writer)
        env.commit(conn=writer)
        env.check(stmt)


@pytest.mark.parametrize("target", MYSQL)
def test_a_quotient_aggregate_is_announced_as_the_exact_group_recompute(make_env, target: Target) -> None:
    """The fallback is announced with the fixed lead phrase, its reason, cost and how to change it, per view
    shape; a view of other aggregates keeps the algebraic delta without the announcement."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_QUOTIENT_TABLE])
    quotient = env.register(_QUOTIENT_VIEWS[0])
    messages = [d.message for d in quotient.strategy_diagnostics]
    assert any(m.startswith("exact result required: falling back to strategy group-scoped recompute") for m in messages), messages
    plain = env.register(ViewDef("v_plain", "SELECT g, SUM(v * 3) AS s, COUNT(DISTINCT v) AS c FROM t GROUP BY g"))
    assert not [d for d in plain.strategy_diagnostics if "quotient" in d.message], plain.strategy_diagnostics
    # The remedy the message names: the quotient of the aggregate, not the aggregate of the quotient.
    remedy = env.register(ViewDef("v_remedy", "SELECT g, SUM(v) / 3 AS q FROM t GROUP BY g"))
    assert not [d for d in remedy.strategy_diagnostics if "quotient" in d.message], remedy.strategy_diagnostics


@pytest.mark.parametrize("target", MYSQL)
def test_the_maximum_of_a_quotient_follows_an_update_of_its_row(make_env, target: Target) -> None:
    """Lowering the row that holds MAX(v / 7) lowers the stored maximum (it did not on MySQL 8.4.13 while the
    extreme was kept by a fold: the stored 1.4286 stayed)."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=["CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, KEY (g))"])
    env.execute("INSERT INTO t VALUES (1, 1, 10), (2, 1, 3)")
    env.commit()
    env.views = [ViewDef("v_max_div", "SELECT g, MAX(v / 7) AS m FROM t GROUP BY g")]
    env.register(env.views[0])
    env.execute("UPDATE t SET v = 8 WHERE id = 1")
    env.commit()
    env.check("after lowering the row of the maximum")


_PIN_TABLE = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, x DOUBLE NOT NULL, KEY (g))"
_PIN_STEPS = (
    ("an insert", ("INSERT INTO t VALUES (10, 1, 7, 0.5), (11, 3, 1, 4.0)",)),
    ("an update between groups", ("UPDATE t SET g = 3 - g WHERE id IN (1, 10)",)),
    ("an update of the values", ("UPDATE t SET v = v + 5, x = x * 2 WHERE g = 2",)),
    ("a delete", ("DELETE FROM t WHERE id = 2",)),
)


def _pin_env(make_env: Any, target: Target) -> Env:
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_PIN_TABLE])
    env.execute("INSERT INTO t VALUES (1, 1, 3, 1.5), (2, 1, 4, 2.25), (3, 2, 9, 7.125), (4, 2, 10, 0.25)")
    env.commit()
    return env


def _check_pin_steps(env: Env, writer_settings: Sequence[str]) -> None:
    """Writers with other ``div_precision_increment`` and ``group_concat_max_len`` than the registering session's;
    every step rolled back and committed, compared with the live views, and the writer's settings given back."""
    for setting in writer_settings:
        writer = env.connect()
        writer.cursor().execute(f"SET SESSION {setting}")
        for label, stmts in _PIN_STEPS:
            for stmt in stmts:
                env.execute(stmt, conn=writer)
            env.rollback(conn=writer)
            env.check(f"{label} rolled back, writer with {setting}")
            for stmt in stmts:
                env.execute(stmt, conn=writer)
            env.commit(conn=writer)
            env.check(f"{label}, writer with {setting}")
        name = setting.split("=")[0].strip()
        assert _rows(env, f"SELECT @@SESSION.{name}", conn=writer) == ((int(setting.split("=")[1]),),)
        env.execute("DELETE FROM t WHERE id >= 10")
        env.execute("UPDATE t SET g = CASE id WHEN 1 THEN 1 WHEN 2 THEN 1 ELSE 2 END, v = id + 2, x = id * 0.75 WHERE id < 10")
        env.commit()


@pytest.mark.parametrize("target", MYSQL)
def test_statistical_aggregates_are_pinned_only_where_the_engine_reads_a_setting(make_env, target: Target) -> None:
    """VAR_*, STDDEV_*, STD and VARIANCE read no setting on MySQL 8.4 and 9.7 (the values, the DB-API description
    and the stored column type are the same under div_precision_increment 0, 4, 12 and 30); on MariaDB 10.11 and
    11.8 they follow it over an INT or DECIMAL argument (double(21,0) against double(26,4)) and not over a DOUBLE
    one. A trigger that gave up the pin for a view that reads it would compute with the writer's scale."""
    env = _pin_env(make_env, target)
    mariadb = env.product == "mariadb"
    for vd, pinned in (
        (ViewDef("v_sint", "SELECT g, VAR_POP(v) AS a FROM t GROUP BY g"), mariadb),
        (ViewDef("v_sdbl", "SELECT g, STDDEV_POP(x) AS a, VARIANCE(x) AS b, COUNT(*) AS n FROM t GROUP BY g"), False),
    ):
        env.views.append(vd)
        # MariaDB rounds an exact argument's statistic to the scale it fixes: only the opt-in registers it
        accept = ["FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED", "FLOAT_REASSOCIATION_ALLOWED"]
        plan = env.register(vd, accept_limitations=accept)
        after = [ddl for ddl in plan.trigger_ddls if "\nAFTER " in ddl]
        assert after
        assert all(("DEFAULT @@SESSION.div_precision_increment;" in ddl) == pinned for ddl in after), (vd.name, pinned)
        assert not any("group_concat_max_len" in ddl for ddl in plan.trigger_ddls), vd.name
    env.check("registered")
    _check_pin_steps(env, ("div_precision_increment = 0", "div_precision_increment = 12", "group_concat_max_len = 5"))


@pytest.mark.parametrize("target", MYSQL)
def test_a_window_a_subquery_and_a_cte_are_pinned_only_when_what_they_hold_reads_a_setting(make_env, target: Target) -> None:
    """A window, a subquery or a CTE reads nothing itself; a quotient or a concatenation inside one keeps its pin
    (a writer with another scale would store another quotient), and one without them has none."""
    env = _pin_env(make_env, target)
    division = "DEFAULT @@SESSION.div_precision_increment;"
    concat = "DEFAULT @@SESSION.group_concat_max_len;"
    for vd, pins in (
        (ViewDef("v_win_div", "SELECT id, v / 3 AS q, SUM(v) OVER (PARTITION BY g) AS s FROM t"), (division,)),
        (ViewDef("v_win_avg", "SELECT id, AVG(v) OVER (PARTITION BY g) AS a FROM t"), (division,)),
        (ViewDef("v_sub_div", "SELECT id, (SELECT SUM(b.v / 3) FROM t b WHERE b.g = t.g) AS m FROM t"), (division,)),
        (ViewDef("v_cte_div", "WITH c AS (SELECT g, SUM(v / 7) AS s FROM t GROUP BY g) SELECT g, s FROM c"), (division,)),
        (
            ViewDef("v_cte_gc", "WITH c AS (SELECT g, GROUP_CONCAT(v ORDER BY id) AS k FROM t GROUP BY g) SELECT g, k FROM c"),
            (concat,),
        ),
        (ViewDef("v_win_plain", "SELECT id, SUM(v) OVER (PARTITION BY g) AS s, COUNT(*) OVER (PARTITION BY g) AS n FROM t"), ()),
        (ViewDef("v_sub_plain", "SELECT id, CAST((SELECT MAX(b.v) FROM t b WHERE b.g = t.g) AS SIGNED) AS m FROM t"), ()),
        (ViewDef("v_cte_plain", "WITH c AS (SELECT g, SUM(v) AS s FROM t GROUP BY g) SELECT g, s FROM c"), ()),
        (ViewDef("v_union_plain", "SELECT id, v FROM t UNION ALL SELECT id + 100, v FROM t"), ()),
    ):
        env.views.append(vd)
        plan = env.register(vd)
        after = [ddl for ddl in plan.trigger_ddls if "\nAFTER " in ddl]
        assert after, vd.name
        for ddl in after:
            assert (division in ddl) == (division in pins), (vd.name, "division")
            assert (concat in ddl) == (concat in pins), (vd.name, "concatenation")
    env.check("registered")
    _check_pin_steps(env, ("div_precision_increment = 0", "div_precision_increment = 12", "group_concat_max_len = 5"))


_GC_TABLE = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, tx VARCHAR(200))"
_GC_VIEW = ViewDef("v_gc", "SELECT g, GROUP_CONCAT(tx ORDER BY id) AS k FROM t GROUP BY g")


def _gc_env(make_env: Any, target: Target, max_len: int) -> Env:
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_GC_TABLE])
    env.execute("INSERT INTO t VALUES (1, 1, 'a'), (2, 1, 'b')")
    env.commit()
    env.execute(f"SET SESSION group_concat_max_len = {max_len}")
    env.views = [_GC_VIEW]
    env.register(_GC_VIEW)
    return env


@pytest.mark.parametrize("target", MYSQL)
def test_group_concat_writer_with_another_max_len_is_maintained_exactly(make_env, target: Target) -> None:
    """A writer whose ``group_concat_max_len`` is shorter would cut the text in the trigger (error 1260 in a
    strict statement); a longer one would store more than the column holds (1406). Neither happens."""
    env = _gc_env(make_env, target, 300)
    for writer_max_len, first_id in ((50, 10), (1_000_000, 30)):
        writer = env.connect()
        writer.cursor().execute(f"SET SESSION group_concat_max_len = {writer_max_len}")
        for i in range(first_id, first_id + 3):  # the group grows by about 60 characters, within the registered 300
            env.execute(f"INSERT INTO t VALUES ({i}, 1, REPEAT('x', 20))", conn=writer)
        env.commit(conn=writer)
        env.check(f"inserts by a writer with group_concat_max_len = {writer_max_len}")
        env.execute(f"UPDATE t SET tx = REPEAT('y', 30) WHERE id IN ({first_id}, {first_id + 1})", conn=writer)
        env.rollback(conn=writer)
        env.check("rolled back update")
        env.execute(f"DELETE FROM t WHERE id = {first_id + 2}", conn=writer)
        env.commit(conn=writer)
        env.check("delete")
        assert _rows(env, "SELECT @@SESSION.group_concat_max_len", conn=writer) == ((writer_max_len,),)


@pytest.mark.parametrize("target", MYSQL)
def test_a_group_concat_cut_at_write_is_refused_with_the_remedy_and_the_remedy_works(make_env, target: Target) -> None:
    """The engine stops a strict DML statement that would store a cut GROUP_CONCAT (a plain SELECT returns the
    cut text, which a stored result cannot reproduce): the writer gets the matview message, the view is
    unchanged and the writer's setting is back. Registering again under a larger setting is the remedy."""
    env = _gc_env(make_env, target, 300)
    writer = env.connect()
    writer.cursor().execute("SET SESSION group_concat_max_len = 1000000")
    with pytest.raises(Exception) as refused:
        for i in range(10, 22):  # about 1200 characters
            env.execute(f"INSERT INTO t VALUES ({i}, 1, REPEAT('x', 100))", conn=writer)
    env.rollback(conn=writer)
    assert refused.value.args[0] == 1644 and "re-register with a larger one" in str(refused.value), refused.value
    env.check("after the refused insert")
    assert _rows(env, "SELECT @@SESSION.group_concat_max_len", conn=writer) == ((1_000_000,),)
    env.manager.drop_view("v_gc")
    env.commit()
    env.execute("SET SESSION group_concat_max_len = 500")
    env.register(_GC_VIEW)
    for i in range(10, 22):  # about 480 characters
        env.execute(f"INSERT INTO t VALUES ({i}, 1, REPEAT('x', 39))", conn=writer)
    env.commit(conn=writer)
    env.check("after the remedy")


@pytest.mark.parametrize("target", MYSQL)
def test_a_trigger_that_fails_gives_the_writers_settings_back(make_env, target: Target) -> None:
    """A statement that fails inside a trigger (here a division by zero, an error in a strict statement) leaves the
    writer's settings as they were: the handler of the trigger runs before the error reaches the writer."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=["CREATE TABLE t (id INT PRIMARY KEY, v INT NOT NULL)"])
    env.views = [ViewDef("v_fail", "SELECT id, 1 / v AS q FROM t")]
    env.register(env.views[0])
    writer = env.connect()
    writer.cursor().execute("SET SESSION div_precision_increment = 1")
    with pytest.raises(Exception) as failed:
        env.execute("INSERT INTO t VALUES (1, 0)", conn=writer)
    env.rollback(conn=writer)
    assert failed.value.args[0] in (1365, 1048), failed.value
    assert _rows(env, "SELECT @@SESSION.div_precision_increment", conn=writer) == ((1,),)
    env.execute("INSERT INTO t VALUES (2, 3)", conn=writer)
    env.commit(conn=writer)
    env.check("after the failed statement")


@pytest.mark.parametrize("target", MYSQL)
@pytest.mark.parametrize(
    "select, holder_sql, waiter_sql",
    [
        # The aggregate of a quotient is recomputed after the group row is locked by the BEFORE trigger, which sets
        # no pin: the lock wait happens while the writer's settings are still in place.
        pytest.param(
            "SELECT g, SUM(v / 7) AS m, COUNT(*) AS n FROM t GROUP BY g",
            "UPDATE t SET v = v + 1 WHERE id = 1", "INSERT INTO t VALUES (30, 1, 3)", id="locked-before-the-pins",
        ),
        # A quotient group key is folded in the AFTER trigger, which sets the pin first and then waits for the row.
        pytest.param(
            "SELECT g, v / 7 AS q, COUNT(*) AS n FROM t GROUP BY g, v / 7",
            "UPDATE t SET v = 6 WHERE id = 1", "INSERT INTO t VALUES (30, 1, 6)",
            id="locked-after-the-pins",
            marks=pytest.mark.xfail(strict=True, reason="the server runs no handler for a lock wait timeout inside a trigger (TODO.md)"),
        ),
    ],
)
def test_a_lock_wait_timeout_in_a_trigger_gives_the_writers_settings_back(
    make_env, target: Target, select: str, holder_sql: str, waiter_sql: str
) -> None:
    """Known gap: error 1205 (and a deadlock) inside the trigger is not offered to its handlers, so a writer whose
    trigger waits after setting the pins keeps the registered settings in its session after the failed statement
    (the view itself is right: the statement is undone). Same for the UTC time zone pin of TIMESTAMP views."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=["CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, KEY (g))"])
    env.execute("INSERT INTO t VALUES (1, 1, 5)")
    env.commit()
    env.views = [ViewDef("v_lock", select)]
    env.register(env.views[0])
    holder = env.connect()
    holder.cursor().execute(holder_sql)  # holds the row of the group in the store
    waiter = env.connect()
    waiter.cursor().execute("SET SESSION div_precision_increment = 1")
    waiter.cursor().execute("SET SESSION innodb_lock_wait_timeout = 1")
    with pytest.raises(Exception) as failed:
        env.execute(waiter_sql, conn=waiter)
    holder.rollback()
    env.rollback(conn=waiter)
    assert failed.value.args[0] == 1205, failed.value
    assert _rows(env, "SELECT @@SESSION.div_precision_increment", conn=waiter) == ((1,),)


@pytest.mark.parametrize("target", MYSQL)
def test_a_cut_concatenation_under_a_non_strict_sql_mode_is_maintained_not_refused(make_env, target: Target) -> None:
    """Registered under ``sql_mode = ''`` the triggers cut the text with a warning (error 1260 only in a strict
    statement), as a read of the view in that mode does: the writers' statements go through and the stored text is
    the cut one, equal to the live view. A handler for the code would turn the warning into a refusal."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_GC_TABLE])
    env.execute("SET SESSION sql_mode = ''")
    env.execute("SET SESSION group_concat_max_len = 20")
    env.views = [_GC_VIEW]
    env.register(_GC_VIEW)
    writer = env.connect()
    writer.cursor().execute("SET SESSION sql_mode = ''")
    for i, text in enumerate(("aaaa", "bbbb", "cccccc", "ccc"), start=1):
        env.execute(f"INSERT INTO t VALUES ({i}, 1, '{text}')", conn=writer)
    env.commit(conn=writer)
    env.check("a group longer than the registered length")
    env.execute("UPDATE t SET tx = REPEAT('z', 30) WHERE id = 2", conn=writer)
    env.commit(conn=writer)
    env.check("an update of a row of the cut group")


@pytest.mark.parametrize("target", MYSQL)
def test_a_cut_json_arrayagg_is_refused_in_its_own_words(make_env, target: Target) -> None:
    """MariaDB cuts JSON_ARRAYAGG at ``group_concat_max_len`` as well: the refusal names it, not only GROUP_CONCAT."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_GC_TABLE])
    if env.product != "mariadb":
        pytest.skip("JSON_ARRAYAGG is not limited by group_concat_max_len on MySQL")
    env.execute("INSERT INTO t VALUES (1, 1, 'a')")
    env.commit()
    env.execute("SET SESSION group_concat_max_len = 60")
    env.views = [ViewDef("v_json", "SELECT g, JSON_ARRAYAGG(tx) AS k FROM t GROUP BY g")]
    env.register(env.views[0])
    env.check("registered")
    with pytest.raises(Exception) as refused:
        for i in range(2, 20):
            env.execute(f"INSERT INTO t VALUES ({i}, 1, REPEAT('x', 10))")
    env.rollback()
    assert refused.value.args[0] == 1644 and "JSON_ARRAYAGG" in str(refused.value), refused.value
    env.check("after the refused insert")


@pytest.mark.parametrize("target", MYSQL)
def test_a_bulk_change_from_a_session_with_other_settings_is_exact(make_env, target: Target) -> None:
    """``bulk_changes`` refills the view from the session of its caller, which need not be the registering one:
    the fill runs under the registered settings. ``1 / 20001`` is 0.0000 at 4 digits but rounds to 0.0001 when
    first computed at 8 (the caller's scale) and then stored at 4."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=["CREATE TABLE t (id INT PRIMARY KEY, v INT NOT NULL)"])
    env.views = [ViewDef("v_bulk", "SELECT id, v / 20001 AS q FROM t")]
    env.register(env.views[0])
    caller = env.connect()
    caller.cursor().execute("SET SESSION div_precision_increment = 8")
    other = MaterializedViewManager(caller, dialect=target.dialect)
    with other.bulk_changes(["v_bulk"]):
        caller.cursor().execute("INSERT INTO t VALUES (1, 1), (2, 20001)")
    caller.commit()
    env.check("after the bulk change")
    assert _rows(env, "SELECT @@SESSION.div_precision_increment", conn=caller) == ((8,),)
    writer = env.connect()
    writer.cursor().execute("SET SESSION div_precision_increment = 11")
    env.execute("INSERT INTO t VALUES (3, 1)", conn=writer)
    env.commit(conn=writer)
    env.check("a write after the bulk change")


@pytest.mark.parametrize("target", MYSQL)
def test_a_session_with_other_settings_finds_the_views_registered_under_theirs_unchanged(make_env, target: Target) -> None:
    """The drift check (and the repair, which recompiles the same way) types a quotient or a concatenation under
    the settings the view was registered with, not under the caller's: a caller with another
    ``div_precision_increment`` sees no drift, and a repair does not refuse or rebuild."""
    env: Env = make_env(target, views=[], seed=False, schema_sql=["CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, tx VARCHAR(200), KEY (g))"])
    env.execute("INSERT INTO t VALUES (1, 1, 10, 'a'), (2, 1, 20, 'b')")
    env.commit()
    env.views = [
        ViewDef("v_q", "SELECT id, v / 3 AS q FROM t"),
        ViewDef("v_avg", "SELECT g, AVG(v) AS a, SUM(v / 7) AS m FROM t GROUP BY g"),
        _GC_VIEW,
    ]
    env.execute("SET SESSION group_concat_max_len = 300")
    for vd in env.views:
        env.register(vd)
    env.check("registered")
    caller = env.connect()
    caller.cursor().execute("SET SESSION div_precision_increment = 1")
    caller.cursor().execute("SET SESSION group_concat_max_len = 3")
    other = MaterializedViewManager(caller, dialect=target.dialect)
    assert other.check_schema_drift() == {"v_q": "ok", "v_avg": "ok", "v_gc": "ok"}
    other.repair_view()
    caller.commit()
    env.check("after the repair from the other session")
    assert _rows(env, "SELECT @@SESSION.div_precision_increment", conn=caller) == ((1,),)
    assert env.manager.check_schema_drift() == {"v_q": "ok", "v_avg": "ok", "v_gc": "ok"}


@pytest.mark.parametrize("target", MYSQL)
def test_a_group_concat_bulk_change_from_a_session_with_a_longer_max_len_is_refused_with_the_remedy(make_env, target: Target) -> None:
    """The refill runs under the registered length: a result longer than it is refused with the remedy (as at
    registration and at a write), not stored longer than a later read of the view under the same length gives."""
    env = _gc_env(make_env, target, 300)
    caller = env.connect()
    caller.cursor().execute("SET SESSION group_concat_max_len = 1000000")
    other = MaterializedViewManager(caller, dialect=target.dialect)
    with pytest.raises(UnsupportedMaterializedViewError, match="register the view again"):
        with other.bulk_changes(["v_gc"]):
            for i in range(10, 30):  # about 800 characters
                caller.cursor().execute(f"INSERT INTO t VALUES ({i}, 1, REPEAT('x', 40))")
    caller.rollback()
    env.check("after the refused bulk change")
    assert _rows(env, "SELECT @@SESSION.group_concat_max_len", conn=caller) == ((1_000_000,),)


@pytest.mark.parametrize("target", MYSQL)
def test_registering_a_view_whose_group_concat_is_cut_is_refused_with_the_remedy(make_env, target: Target) -> None:
    env: Env = make_env(target, views=[], seed=False, schema_sql=[_GC_TABLE])
    for i in range(1, 31):  # the group is 330 characters long
        env.execute(f"INSERT INTO t VALUES ({i}, 1, REPEAT('x', 10))")
    env.commit()
    env.execute("SET SESSION group_concat_max_len = 100")
    env.views = [_GC_VIEW]
    with pytest.raises(UnsupportedMaterializedViewError) as refused:
        env.register(_GC_VIEW)
    env.rollback()
    assert "SET SESSION group_concat_max_len" in str(refused.value), str(refused.value)
    assert _rows(env, "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                      "AND TABLE_NAME LIKE '\\_\\_matview\\_store%'") == ((0,),)
    env.execute("SET SESSION group_concat_max_len = 400")
    env.register(_GC_VIEW)
    env.check("registered under the remedy")
    env.execute("INSERT INTO t VALUES (100, 1, REPEAT('z', 10))")
    env.commit()
    env.check("insert")
