"""MariaDB: group-scoped and join maintenance with PAD SPACE text keys.

MariaDB (10.11 and 11.8 verified, any version with ``subquery_cache``) caches
the result of a correlated subquery by the values of its outer references,
comparing them with the column's collation. For a PAD SPACE collation (the
server default ``utf8mb4_unicode_ci``/``utf8mb4_general_ci``) ``'a'`` and
``'a '`` are the same cache key, so ``EXISTS (SELECT 1 FROM n WHERE
LENGTH(t1.h) = LENGTH(n.h))`` answers for every row of ``t1`` with the answer
computed for the first of its PAD-equal values. The group-scoped recompute
selects the rows of the affected groups with exactly such a predicate (the
group key is an expression of a source column), so its INSERT dropped or
duplicated groups (review finding F19). The generated statements must run
with ``subquery_cache=off`` (``SET STATEMENT``).

Differential oracle: the original ``SELECT`` on the same native state, exact
comparison (harness of ``test_native_bulk_statements``). Views come from a small
grammar (join kind x ON condition x group-key expression x aggregate); the data
holds values equal under PAD SPACE but different (``'a'``, ``'a '``, ``'a  '``),
different only in case, empty and NULL.
"""

from __future__ import annotations

import random
from typing import List, Tuple

import pytest

import test_native_bulk_statements as bulk
from test_native_bulk_statements import Env, ViewDef, _params

make_env = bulk.make_env  # the shared environment fixture

SCHEMA = [
    "CREATE TABLE t1 (id INT PRIMARY KEY, g INT, h VARCHAR(8), x INT) ENGINE=InnoDB",
    "CREATE TABLE t2 (id INT PRIMARY KEY, a INT, w INT, k VARCHAR(8)) ENGINE=InnoDB",
]

JOINS = ("LEFT JOIN", "JOIN")
ON_CONDITIONS = ("t1.g = t2.a AND t1.h = t2.k", "t1.g = t2.a", "t1.h = t2.k")
# Group keys: expressions of PAD SPACE columns whose value differs between PAD-equal inputs,
# and plain integer columns of either side. (The CASTs pin the result type: a bare MariaDB
# LENGTH() is an INT the view stores as BIGINT, a separate divergence with its own tests.)
KEY_EXPRESSIONS = (
    ("CAST(LENGTH(t1.h) AS SIGNED)", "t2.w"),
    ("CAST(CHAR_LENGTH(t1.h) AS SIGNED)", "t1.g"),
    ("CAST(LENGTH(t2.k) AS SIGNED)", "t1.g"),
    ("CAST(LENGTH(CONCAT(t1.h, '|')) AS SIGNED)", "t2.w"),
    ("t1.g", "t2.w"),
)
AGGREGATES = ("COUNT(*) AS c", "COUNT(t2.id) AS c, MAX(t1.x) AS m")
H_VALUES = ("'a'", "'a '", "'a  '", "'A'", "'b'", "''", "' '", "NULL")


def _grammar_views(count: int = 6) -> List[ViewDef]:
    """``count`` views; with ``count`` >= 5 every option of every dimension occurs."""
    views = []
    for i in range(count):
        join = JOINS[i % len(JOINS)]
        on = ON_CONDITIONS[(i + i // 3) % len(ON_CONDITIONS)]
        k0, k1 = KEY_EXPRESSIONS[i % len(KEY_EXPRESSIONS)]
        agg = AGGREGATES[(i // 2) % len(AGGREGATES)]
        views.append(ViewDef(
            f"v{i}", f"SELECT {k0} AS k0, {k1} AS k1, {agg} FROM t1 {join} t2 ON {on} GROUP BY {k0}, {k1}",
            families=("mysql",),
        ))
    return views


def _dml(seed: int, steps: int = 40) -> List[str]:
    rng = random.Random(seed)

    def h() -> str:
        return rng.choice(H_VALUES)

    def small(null: bool = True) -> str:
        return rng.choice(["NULL", "0", "1", "2"] if null else ["0", "1", "2"])

    out: List[str] = []
    next_id = {"t1": 1, "t2": 1}
    for _ in range(steps):
        kind = rng.choice(["ins1", "ins2", "upd_h", "upd_k", "upd_g", "upd_a", "upd_w", "del1", "del2", "ins_pair"])
        if kind == "ins1":
            out.append(f"INSERT INTO t1 (id, g, h, x) VALUES ({next_id['t1']}, {small()}, {h()}, {small()})")
            next_id["t1"] += 1
        elif kind == "ins2":
            out.append(f"INSERT INTO t2 (id, a, w, k) VALUES ({next_id['t2']}, {small()}, {small()}, {h()})")
            next_id["t2"] += 1
        elif kind == "ins_pair":  # two rows equal under PAD SPACE in one statement
            out.append(f"INSERT INTO t1 (id, g, h, x) VALUES ({next_id['t1']}, 1, 'a', 1), ({next_id['t1'] + 1}, 1, 'a ', 2)")
            next_id["t1"] += 2
        elif kind == "upd_h":
            out.append(f"UPDATE t1 SET h = {h()} WHERE id = {rng.randint(1, max(1, next_id['t1'] - 1))}")
        elif kind == "upd_k":
            out.append(f"UPDATE t2 SET k = {h()} WHERE id = {rng.randint(1, max(1, next_id['t2'] - 1))}")
        elif kind == "upd_g":
            out.append(f"UPDATE t1 SET g = {small()} WHERE id = {rng.randint(1, max(1, next_id['t1'] - 1))}")
        elif kind == "upd_a":
            out.append(f"UPDATE t2 SET a = {small()} WHERE id = {rng.randint(1, max(1, next_id['t2'] - 1))}")
        elif kind == "upd_w":
            out.append(f"UPDATE t2 SET w = {small()} WHERE id = {rng.randint(1, max(1, next_id['t2'] - 1))}")
        elif kind == "del1":
            out.append(f"DELETE FROM t1 WHERE id = {rng.randint(1, max(1, next_id['t1'] - 1))}")
        else:
            out.append(f"DELETE FROM t2 WHERE id = {rng.randint(1, max(1, next_id['t2'] - 1))}")
    return out


F19_MINIMAL: Tuple[str, ...] = (
    # the minimized review finding: one pair of PAD-equal values on each side of the join
    "INSERT INTO t1 (id, g, h, x) VALUES (3, -1, 'a ', 0)",
    "INSERT INTO t2 (id, a, w, k) VALUES (5, -1, 0, 'a ')",
    "INSERT INTO t1 (id, g, h, x) VALUES (2, -1, 'a', 0)",
)


@pytest.mark.parametrize("target", _params(("mysql",)))
def test_pad_space_group_keys_after_the_minimized_finding(make_env, target) -> None:
    env: Env = make_env(
        target, schema_sql=SCHEMA, seed=False,
        views=[ViewDef("f19", "SELECT CAST(LENGTH(t1.h) AS SIGNED) AS k0, t2.w AS k1, COUNT(*) AS c FROM t1 LEFT JOIN t2 "
                              "ON t1.g = t2.a AND t1.h = t2.k GROUP BY CAST(LENGTH(t1.h) AS SIGNED), t2.w", families=("mysql",))],
    )
    for i, sql in enumerate(F19_MINIMAL):
        env.execute(sql)
        env.commit()
        env.check(f"step {i}: {sql}")


@pytest.mark.parametrize("target", _params(("mysql",)))
@pytest.mark.parametrize("seed", [1, 2])
def test_pad_space_keys_under_random_dml(make_env, target, seed: int) -> None:
    env: Env = make_env(target, views=_grammar_views(), schema_sql=SCHEMA, seed=False)
    env.check("registration on empty tables")
    for i, sql in enumerate(_dml(seed)):
        env.execute(sql)
        env.commit()
        env.check(f"[seed {seed}] step {i}: {sql}")
    env.execute("UPDATE t1 SET h = 'a ' WHERE h = 'a'")
    env.rollback()
    env.check(f"[seed {seed}] after rollback")


def test_grammar_covers_every_production() -> None:
    views = _grammar_views()
    text = "\n".join(vd.select for vd in views)
    for options in (JOINS, ON_CONDITIONS, AGGREGATES):
        for option in options:
            assert option in text, option
    for pair in KEY_EXPRESSIONS:
        assert f"GROUP BY {pair[0]}, {pair[1]}" in text, pair
    assert len(views) == len({vd.select for vd in views})
    statements = " ".join(_dml(1) + _dml(2))
    for kind in ("INSERT INTO t1", "INSERT INTO t2", "UPDATE t1 SET h", "UPDATE t2 SET k", "UPDATE t1 SET g", "UPDATE t2 SET a",
                 "UPDATE t2 SET w", "DELETE FROM t1", "DELETE FROM t2"):
        assert kind in statements, kind
    assert "'a '" in statements and "NULL" in statements


@pytest.mark.parametrize("dialect, wrapped", [("mariadb", True), ("mysql", False), ("postgres", False), ("sqlite", False)])
def test_only_mariadb_statements_with_a_subquery_run_without_the_cache(dialect: str, wrapped: bool) -> None:
    """Offline: every DML statement of the group-scoped triggers that holds a subquery is prefixed, on MariaDB only."""
    import warnings

    from matview_sync import generate_materialized_view

    schema = (
        "CREATE TABLE t1 (id INT PRIMARY KEY, g INT, h VARCHAR(8)); "
        "CREATE TABLE t2 (id INT PRIMARY KEY, a INT, w INT, k VARCHAR(8));"
    )
    view = (
        "CREATE VIEW mv AS SELECT LENGTH(t1.h) AS k0, t2.w AS k1, COUNT(*) AS c FROM t1 LEFT JOIN t2 "
        "ON t1.g = t2.a AND t1.h = t2.k GROUP BY LENGTH(t1.h), t2.w"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = generate_materialized_view(
            schema, view, dialect=dialect,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"] if dialect in ("mysql", "mariadb") else None,
        )
    ddl = "\n".join(plan.trigger_ddls)
    prefix = "SET STATEMENT optimizer_switch='subquery_cache=off' FOR "
    assert (prefix in ddl) is wrapped
    if wrapped:
        # every INSERT/DELETE of the maintenance that holds a subquery is prefixed, none twice
        assert ddl.count(prefix + "INSERT") >= 1 and ddl.count(prefix + "DELETE") >= 1
        assert prefix + prefix not in ddl
        assert "SET STATEMENT optimizer_switch='subquery_cache=off' FOR SET" not in ddl
