"""MariaDB: group-scoped and join maintenance with PAD SPACE text keys.

MariaDB (10.11, 11.8 and 12.3 verified; any version with ``subquery_cache``)
caches the result of a correlated subquery by the values of its outer
references, compared with the column's collation. For a PAD SPACE collation (the
server default ``utf8mb4_unicode_ci``/``utf8mb4_general_ci``) ``'a'`` and
``'a '`` are the same cache key, so ``EXISTS (SELECT 1 FROM n WHERE
LENGTH(t1.h) = LENGTH(n.h))`` answers for every row of ``t1`` with the answer
computed for the first of its PAD-equal values.

Two requirements follow, and they pull in opposite directions:

* The group-scoped recompute selects the rows of the affected groups with such a
  predicate when a group key is an expression of a source column, so a predicate
  that matview generates must not be keyed by raw base-table columns (review
  finding F19): it was dropping or duplicating groups.
* The view's own subqueries must run exactly as a live read of the view runs
  them, cache on: the materialized view is what the live view returns, whatever
  that is. Turning the cache off for a statement that contains the view's query
  makes the stored result differ from a live read (review of the first fix).

So the generated predicate is built to be immune (its outer references are group
key values, never raw base-table columns) and no statement switches the cache off.

Differential oracle: the original ``SELECT`` on the same native state, exact
comparison (harness of ``test_native_bulk_statements``). Views come from a small
grammar (join kind x ON condition x group-key expression x aggregate) plus views
with their own correlated subquery; the data holds values equal under PAD SPACE
but different (``'a'``, ``'a '``, ``'a  '``), different only in case, empty and
NULL.
"""

from __future__ import annotations

import random
import warnings
from typing import Dict, Iterator, List, Tuple

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

import test_native_bulk_statements as bulk
from matview.maintenance.tier2 import Tier2Mixin
from matview.sql_frontend import _tokenize_sql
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


# ---------------------------------------------------------------------------
# The view's own correlated subqueries run as a live read runs them
# ---------------------------------------------------------------------------

SUBQUERY_SCHEMA = [
    "CREATE TABLE t1 (id INT PRIMARY KEY, g INT, h VARCHAR(8)) ENGINE=InnoDB",
    "CREATE TABLE n (id INT PRIMARY KEY, h VARCHAR(8)) ENGINE=InnoDB",
]
# A correlated EXISTS on a PAD SPACE column through an expression, as a filter (full refresh of the
# original query) and under a group-scoped recompute; each is the view the user wrote.
SUBQUERY_VIEWS = [
    ViewDef("ve", "SELECT t1.id AS id FROM t1 WHERE EXISTS (SELECT 1 FROM n WHERE LENGTH(t1.h) = LENGTH(n.h))", families=("mysql",)),
    ViewDef("vg", "SELECT t1.g AS g, COUNT(*) AS c FROM t1 WHERE EXISTS (SELECT 1 FROM n WHERE LENGTH(t1.h) = LENGTH(n.h)) "
                  "GROUP BY t1.g", families=("mysql",)),
]
SUBQUERY_MINIMAL: Tuple[str, ...] = (
    # the review reproduction: the first t1 row the subquery cache sees is not the last PAD-equal one
    "INSERT INTO n VALUES (1, 'a ')",
    "INSERT INTO t1 VALUES (1, 1, 'a'), (2, 1, 'a '), (3, 2, 'a  ')",
    "INSERT INTO t1 VALUES (4, 2, 'a ')",
    "UPDATE t1 SET g = g + 1",
    "UPDATE n SET h = 'a  '",
    "INSERT INTO n VALUES (2, 'a')",
    "DELETE FROM t1 WHERE id = 2",
    "DELETE FROM n WHERE id = 1",
)


def _subquery_dml(seed: int, steps: int = 30) -> List[str]:
    rng = random.Random(seed)
    out: List[str] = []
    next_id = {"t1": 100, "n": 100}  # clear of the ids of SUBQUERY_MINIMAL
    for _ in range(steps):
        kind = rng.choice(["ins_t1", "ins_n", "upd_t1_h", "upd_n_h", "upd_g", "del_t1", "del_n"])
        h = rng.choice(H_VALUES)
        if kind in ("ins_t1", "ins_n"):
            table = kind[4:]
            row = f"({next_id[table]}, {rng.choice(['NULL', '1', '2'])}, {h})" if table == "t1" else f"({next_id[table]}, {h})"
            out.append(f"INSERT INTO {table} VALUES {row}")
            next_id[table] += 1
        elif kind == "upd_t1_h":
            out.append(f"UPDATE t1 SET h = {h} WHERE id = {rng.randint(1, next_id['t1'])}")
        elif kind == "upd_n_h":
            out.append(f"UPDATE n SET h = {h} WHERE id = {rng.randint(1, next_id['n'])}")
        elif kind == "upd_g":
            out.append(f"UPDATE t1 SET g = {rng.choice(['NULL', '1', '2'])} WHERE id = {rng.randint(1, next_id['t1'])}")
        elif kind == "del_t1":
            out.append(f"DELETE FROM t1 WHERE id = {rng.randint(1, next_id['t1'])}")
        else:
            out.append(f"DELETE FROM n WHERE id = {rng.randint(1, next_id['n'])}")
    return out


@pytest.mark.parametrize("target", _params(("mysql",)))
def test_the_views_own_correlated_subqueries_run_as_a_live_read_runs_them(make_env, target) -> None:
    env: Env = make_env(target, views=SUBQUERY_VIEWS, schema_sql=SUBQUERY_SCHEMA, seed=False)
    env.check("registration on empty tables")
    for i, sql in enumerate([*SUBQUERY_MINIMAL, *_subquery_dml(3)]):
        env.execute(sql)
        env.commit()
        env.check(f"step {i}: {sql}")


# ---------------------------------------------------------------------------
# Cost: maintenance must not defeat the subquery cache the live view enjoys
# ---------------------------------------------------------------------------

COST_SCHEMA = [
    "CREATE TABLE t1 (id INT PRIMARY KEY, g INT, x INT) ENGINE=InnoDB",
    "CREATE TABLE n (id INT PRIMARY KEY, g INT, y INT) ENGINE=InnoDB",  # no index on n.g: the subquery scans n
]
COST_VIEWS = [
    # the view's own correlated scalar subquery: the full refresh evaluates it once per distinct g with the cache on
    ViewDef("vq", "SELECT t1.id AS id, t1.x AS x FROM t1 WHERE (SELECT SUM(n.y) FROM n WHERE n.g = t1.g) > 0", families=("mysql",)),
    # a group key owned by the other table, a recompute the cache keeps cheap: MAX is not algebraic
    ViewDef("vj", "SELECT n.y AS k, MAX(t1.x) AS m FROM t1 JOIN n ON t1.g = n.g GROUP BY n.y", families=("mysql",)),
]
COST_ROWS = (300, 600)
HANDLER_READS = ("Handler_read_first", "Handler_read_key", "Handler_read_last", "Handler_read_next", "Handler_read_prev",
                 "Handler_read_rnd", "Handler_read_rnd_next")


def _handler_reads(env: Env) -> int:
    cur = env.conn.cursor()
    cur.execute("SHOW SESSION STATUS WHERE Variable_name LIKE 'Handler_read%'")
    status = {name: int(value) for name, value in cur.fetchall()}
    return sum(status[name] for name in HANDLER_READS)


def _reads_of(env: Env, sql: str) -> int:
    before = _handler_reads(env)
    cur = env.conn.cursor()
    cur.execute(sql)
    cur.fetchall() if cur.description else None
    after = _handler_reads(env)
    env.conn.commit()
    return after - before


@pytest.mark.parametrize("target", _params(("mysql",)))
def test_a_single_row_write_costs_a_few_live_reads_not_a_scan_per_row(make_env, target) -> None:
    """With the cache on, a write costs well under one live read of each view (about 0.4x at 300 rows, 0.2x at 600) and
    doubles with the table; with it off the scalar subquery scans ``n`` once per row of ``t1`` (7x a live read at 300
    rows, quadratic: 100x on 3000 rows). Handler reads are deterministic, so the bound fails on any such regression
    and is independent of timing."""
    write_reads: Dict[int, int] = {}
    for rows in COST_ROWS:
        env: Env = make_env(target, views=[], schema_sql=COST_SCHEMA, seed=False)
        if env.product != "mariadb":
            pytest.skip("subquery_cache is a MariaDB optimizer feature")
        env.execute(f"INSERT INTO t1 SELECT seq, seq % 10, seq FROM seq_1_to_{rows}")
        env.execute(f"INSERT INTO n SELECT seq, seq % 10, seq FROM seq_1_to_{rows}")
        env.commit()
        for vd in COST_VIEWS:
            env.register(vd)
        # one write maintains every registered view: its cost is bounded by the live reads of all of them
        live_total = sum(_reads_of(env, vd.select) for vd in COST_VIEWS)
        write_reads[rows] = _reads_of(env, "UPDATE t1 SET x = x + 1 WHERE id = 6")
        assert write_reads[rows] <= 2 * live_total, (rows, write_reads[rows], live_total)
        env.check("after the measured write")
    assert write_reads[COST_ROWS[1]] <= 3 * write_reads[COST_ROWS[0]], write_reads  # linear (2x), not quadratic (4x)


# ---------------------------------------------------------------------------
# Offline: what the generated statements may correlate on
# ---------------------------------------------------------------------------


def _generated_dml(ddl: str) -> Iterator[str]:
    """The DML statements of a generated trigger (tokens: each follows THEN/BEGIN/ELSE or starts a statement)."""
    segment: list = []
    for tok in [*_tokenize_sql(ddl, read="mysql"), None]:
        if tok is not None and tok.token_type != TokenType.SEMICOLON:
            segment.append(tok)
            continue
        for i, first in enumerate(segment):
            if first.token_type in (TokenType.INSERT, TokenType.DELETE, TokenType.UPDATE) and (
                i == 0 or segment[i - 1].text.upper() in ("THEN", "BEGIN", "ELSE")
            ):
                yield ddl[first.start : segment[-1].end + 1]
                break
        segment = []


def _outer_qualifiers(statement: str) -> List[Tuple[str, ...]]:
    """For each subquery nested in ``statement``, the table qualifiers its columns take from outside it."""
    tree = sqlglot.parse_one(statement, read="mysql")
    found = []
    for select in tree.find_all(exp.Select):
        if select.parent is None or select is tree.args.get("expression"):
            continue  # the statement's own SELECT, not a subquery
        local = {(t.alias or t.name).lower() for t in select.find_all(exp.Table)}
        local |= {s.alias.lower() for s in select.find_all(exp.Subquery) if s.alias}
        outer = {c.table.lower() for c in select.find_all(exp.Column) if c.table and c.table.lower() not in local}
        if outer:
            found.append(tuple(sorted(outer)))
    return found


# Correlation on a trigger row (OLD/NEW: constants of the statement), on a group key of the stored result
# (``__matview_store_*``: typed like the key expression, so its comparison is the one the key defines) or on a
# group key column of the filtered source query (``__mv_src``) keeps the subquery cache exact. Any other outer
# column is a raw base-table column: two PAD-equal values share one cached answer.
_EXACT_CORRELATION = ("old", "new", "__mv_src")


def _is_exact_correlation(qualifier: str) -> bool:
    return qualifier in _EXACT_CORRELATION or qualifier.startswith("__matview_store_")


def _catalog() -> List[Tuple[str, str, str]]:
    """(name, create-table script, select) for the views of the shared grammars that have no subquery of their own."""
    out = []
    bulk_schema = "; ".join(s.rstrip(";") for s in bulk.SCHEMA["mysql"]) + ";"
    for vd in [*bulk.VIEWS, *bulk.COMPOSITE_KEY_VIEWS, *bulk.UPDATE_COLUMN_VIEWS]:
        if "mysql" in vd.families:
            out.append((vd.name, bulk_schema, vd.select))
    grammar_schema = "; ".join(s.rstrip(";") for s in SCHEMA) + ";"
    out += [(vd.name, grammar_schema, vd.select) for vd in _grammar_views()]
    return out


def _plan(schema: str, name: str, select: str, dialect: str):
    from matview_sync import generate_materialized_view

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return generate_materialized_view(
            schema, f"CREATE VIEW {name} AS {select}", dialect=dialect,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"], ignore_limitations=True,
        )


def test_mariadb_maintenance_never_correlates_a_subquery_on_a_raw_base_column() -> None:
    """Property over every MariaDB view of the shared native grammars that holds no subquery of its own (so every
    subquery in its generated statements is matview's): its outer references are exact-key columns only."""
    checked = correlated = 0
    for name, schema, select in _catalog():
        assert not list(sqlglot.parse_one(select, read="mysql").find_all(exp.Subquery)), name
        try:
            plan = _plan(schema, name, select, "mariadb")
        except Exception:  # refused views generate nothing: nothing to check
            continue
        checked += 1
        for ddl in plan.trigger_ddls:
            for statement in _generated_dml(ddl):
                correlated += len(_outer_qualifiers(statement))
                raw = _raw_outer_columns(statement)
                assert not raw, f"{name}: a generated subquery correlates on {raw}:\n{statement}"
    assert checked >= 30 and correlated >= 50, (checked, correlated)  # the catalog exercises the subquery builders


@pytest.mark.parametrize("dialect", ["mysql", "postgres", "sqlite"])
def test_only_mariadb_may_decline_the_group_scope_pushdown(monkeypatch, dialect: str) -> None:
    """Declining the in-source predicate is MariaDB's cache workaround. On any other engine a predicate builder that
    declines is a bug and must fail fast, not silently degrade to filtering the whole source query."""
    real = Tier2Mixin._group_scope_predicate_for_table

    def declining(self, base_t, group_mv_cols, lhs_table_alias, record_prefix):
        if lhs_table_alias is None:
            return None
        return real(self, base_t, group_mv_cols, lhs_table_alias, record_prefix)

    monkeypatch.setattr(Tier2Mixin, "_group_scope_predicate_for_table", declining)
    schema = (
        "CREATE TABLE t1 (id INT PRIMARY KEY, g INT, x INT); CREATE TABLE t2 (id INT PRIMARY KEY, a INT, w INT);"
    )
    select = "SELECT t2.w AS w, MAX(t1.x) AS m FROM t1 LEFT JOIN t2 ON t1.g = t2.a GROUP BY t2.w"
    assert _plan(schema, "v", select, "mariadb").trigger_ddls
    with pytest.raises(AssertionError, match="pushdown"):
        _plan(schema, "v", select, dialect)


def _raw_outer_columns(statement: str) -> List[str]:
    return sorted({q for outer in _outer_qualifiers(statement) for q in outer if not _is_exact_correlation(q)})


def test_the_correlation_analysis_flags_the_raw_column_shape() -> None:
    """Sensitivity of the property: the shape the first fix of F19 left in place is flagged, the exact ones are not."""
    raw = ("INSERT INTO s (k) SELECT LENGTH(t1.h) FROM t1 LEFT JOIN t2 ON t1.g = t2.a WHERE EXISTS ("
           "SELECT 1 FROM (SELECT NEW.id AS id, NEW.h AS h FROM DUAL) AS j0 WHERE LENGTH(t1.h) <=> LENGTH(j0.h))")
    assert _raw_outer_columns(raw) == ["t1"]
    exact = ("DELETE FROM __matview_store_v WHERE EXISTS (SELECT 1 FROM (SELECT OLD.id AS id, OLD.h AS h FROM DUAL) AS j0 "
             "WHERE __matview_store_v.k <=> LENGTH(j0.h))")
    assert _outer_qualifiers(exact) and _raw_outer_columns(exact) == []
    src = "INSERT INTO s (k) SELECT k FROM (SELECT 1 AS k) AS __mv_src WHERE EXISTS (SELECT 1 WHERE __mv_src.k = 1)"
    assert _outer_qualifiers(src) == [("__mv_src",)] and _raw_outer_columns(src) == []


@pytest.mark.parametrize("dialect", ["mariadb", "mysql", "postgres", "sqlite"])
def test_no_generated_statement_switches_the_subquery_cache_off(dialect: str) -> None:
    """No engine's maintenance wraps a statement: the view's own subqueries stay as a live read runs them."""
    grammar_schema = "; ".join(s.rstrip(";") for s in SCHEMA) + ";"
    subquery_schema = "; ".join(s.rstrip(";") for s in SUBQUERY_SCHEMA) + ";"
    views = [(vd.name, grammar_schema, vd.select) for vd in _grammar_views()]
    views += [(vd.name, subquery_schema, vd.select) for vd in SUBQUERY_VIEWS]
    for name, schema, select in views:
        ddl = "\n".join(_plan(schema, name, select, dialect).trigger_ddls)
        assert "SET STATEMENT" not in ddl.upper(), (dialect, name)


