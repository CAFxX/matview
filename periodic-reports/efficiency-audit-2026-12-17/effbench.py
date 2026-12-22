"""Efficiency bench for the showcase views: per-row maintenance cost of the
generated objects vs no triggers vs a handwritten set vs targeted ablations.

Every phase runs in its own transaction and is rolled back, so each phase and
variant starts from the same table state.  Single-row phases on server
engines are sent as one multi-statement batch (one round trip), so the
~1.4 ms VM round trip does not swamp the server time.
  effbench.py ENGINE DSN SCALE VARIANT VIEW[,VIEW...]|all OUT.jsonl
VARIANT: none | generated | hand (hand/<engine>/<view>.sql) | abl:<a>[+<b>...]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import statistics
import sys
import time

# The matview checkout under test (default: the repository this file lives in).
WT = os.environ.get("MATVIEW_ROOT", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
sys.path[:0] = [WT, os.path.join(WT, "scripts")]
import sql_showcase as s  # noqa: E402
import matview as ms  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
K = 200          # single-row statements per phase
N = 1000         # rows per multi-row statement
REPS = 3         # last rep collects counters (and the oracle check); others time
ORACLE = os.environ.get("EFFB_ORACLE", "1") == "1"
SLOW = float(os.environ.get("EFFB_SLOW", "4"))
VIEWSKIP = float(os.environ.get("EFFB_VIEWSKIP", "1e12"))

EX = {e.name: e for e in s.EXAMPLES}
ENG = {e.slug: e for e in s.ENGINES}

# main (mutated) table, value-column update, key (group/filter) update
SPEC = {
    "active_customer_labels": ("customers", "region = 'rz'", "active = 1 - active"),
    "sensor_range": ("readings", "value = value + 1", "sensor = 'g0'"),
    "customer_order_stats": ("orders", "status = 'paid'", "customer_id = customer_id + 1"),
    "account_totals": ("payments", "amount = amount + 1", "account = 'g0'"),
    "category_sales": ("sales", "quantity = quantity + 1", "product_id = 1"),
    "customer_totals": ("orders", "amount = amount + 1", "customer_id = 1"),
    "all_customer_emails": ("current_customers", "email = 'zz@x'", "email = 'e1@x'"),
    "daily_event_counts": ("web_events", "event_day = '2024-02-01'", "event_day = '2024-01-01'"),
    "department_headcount": ("employees", "salary = salary + 1", "department_id = 1"),
    "department_names": ("employees", "employee_name = 'zz'", "department_id = 1"),
    "team_scores": ("scores", "score = score + 1", "team = 'g0'"),
    "event_sequence": ("events", "happened_at = '2025-01-01'", "happened_at = '2023-01-01'"),
    "customer_order_rows": ("orders", "amount = amount + 1", "customer_id = 1"),
}
for _unit in ("second", "minute", "hour", "day"):
    SPEC[f"views_per_{_unit}"] = ("page_views", "@viewed_at", "page = '/p0'")

KEYCOL = {"active_customer_labels": "id", "sensor_range": "sensor", "customer_order_stats": "customer_id",
          "account_totals": "account", "category_sales": "category", "customer_totals": "customer_id",
          "all_customer_emails": "email", "daily_event_counts": "event_day", "department_headcount": "department_id",
          "department_names": "department_id", "team_scores": "id", "event_sequence": "id",
          "customer_order_rows": "customer_id"}


def viewed_at_upd(engine: str) -> str:
    return {"sqlite": "viewed_at = viewed_at + 1",
            "postgres": "viewed_at = viewed_at + interval '1 second'"}.get(
        engine, "viewed_at = viewed_at + INTERVAL 1 SECOND")


def col_value(col: str, i: int, G: int, scale: int, engine: str, table: str):
    if col == "id":
        return i
    if col == "note":
        return "x"
    if col in ("name", "employee_name"):
        return f"n{i}"
    if col == "region":
        return None if i % 10 == 0 else f"r{i % 50}"
    if col == "active":
        return 0 if i % 5 == 0 else 1
    if col in ("deleted_at", "cancelled_at"):
        return "2024-01-01" if i % 10 == 0 else None
    if col in ("sensor", "account", "team"):
        return f"g{i % G}"
    if col == "category":
        return f"c{i % 20}"
    if col in ("value", "amount"):
        return None if i % 20 == 0 else (i * 2654435761 % 2**32) % 1000
    if col in ("quantity", "score", "salary"):
        return (i * 2654435761 % 2**32) % 1000
    if col == "customer_id":
        return i % max(1, scale // 10) + 1
    if col == "product_id":
        return i % G + 1
    if col == "department_id":
        return i % G
    if col == "status":
        return "paid" if i % 2 else "open"
    if col == "currency":
        return ("EUR", "USD", "GBP")[i % 3]
    if col == "email":
        return f"e{i if table == 'current_customers' else i + scale // 2}@x"
    if col == "event_day":
        return f"2024-01-{i % 28 + 1:02d}"
    if col == "hire_date":
        return (dt.date(2000, 1, 1) + dt.timedelta(days=i % 9000)).isoformat()
    if col == "happened_at":
        return (dt.datetime(2024, 1, 1) + dt.timedelta(seconds=i * 13 % 10**7)).isoformat(" ")
    if col == "page":
        return f"/p{i % G}"
    if col == "viewed_at":
        t = 1_700_000_000 + i * 7
        return t if engine == "sqlite" else dt.datetime(2023, 11, 14) + dt.timedelta(seconds=i * 7)
    if col == "user_id":
        return i % 1000
    raise KeyError(col)


def table_sizes(view: str, scale: int) -> dict:
    if view in ("customer_totals", "customer_order_rows"):
        return {"customers": scale // 10, "orders": scale}
    if view == "category_sales":
        return {"products": max(1, scale // 100), "sales": scale}
    return {}


# The showcase writes two views in PostgreSQL syntax that a live MySQL/MariaDB server cannot bind
# (FILTER, STRING_AGG ... ORDER BY); measure their native spellings there.
def view_sql(ex, eng, engine: str) -> str:
    sql = ex.view_sql_for(eng)
    if engine in ("mysql", "mariadb") and ex.name == "customer_order_stats":
        sql = sql.replace("COUNT(*) FILTER (WHERE status = 'paid')", "COUNT(CASE WHEN status = 'paid' THEN 1 END)")
    if engine in ("mysql", "mariadb") and ex.name == "department_names":
        sql = sql.replace("STRING_AGG(employee_name, ', ' ORDER BY hire_date, id)", "GROUP_CONCAT(employee_name ORDER BY hire_date, id SEPARATOR ', ')")
    return sql


def split_tables(schema_sql: str):
    out = []
    for stmt in schema_sql.split(";"):
        stmt = stmt.strip()
        if not stmt:
            continue
        m = re.match(r"CREATE TABLE (\w+) \((.*)\)(?: STRICT)?$", stmt, re.S)
        cols = [line.strip().split()[0] for line in m.group(2).split(",\n")] if m else []
        out.append((m.group(1) if m else None, cols, stmt))
    return out


def lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


class DB:
    def __init__(self, engine: str, dsn: str, dbname: str):
        self.engine, self.dsn, self.dbname = engine, dsn, dbname
        self.ph = "?" if engine == "sqlite" else "%s"
        if engine == "sqlite":
            import sqlite3
            path = os.path.join(dsn, dbname + ".db")
            for suf in ("", "-wal", "-shm"):
                if os.path.exists(path + suf):
                    os.remove(path + suf)
            self.conn = sqlite3.connect(path, isolation_level=None)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
        elif engine == "postgres":
            import psycopg2
            adm = psycopg2.connect(dsn + "/postgres")
            adm.autocommit = True
            adm.cursor().execute(f"DROP DATABASE IF EXISTS {dbname}")
            adm.cursor().execute(f"CREATE DATABASE {dbname}")
            adm.close()
            self.conn = psycopg2.connect(dsn + "/" + dbname)
            self.conn.autocommit = True
            self.ex("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        else:
            import pymysql
            import pymysql.constants.CLIENT
            host, port = dsn.split(":")
            adm = pymysql.connect(host=host, port=int(port), user="root", password="password", autocommit=True)
            adm.cursor().execute(f"DROP DATABASE IF EXISTS {dbname}")
            adm.cursor().execute(f"CREATE DATABASE {dbname}")
            adm.close()
            self.conn = pymysql.connect(host=host, port=int(port), user="root", password="password",
                                        database=dbname, autocommit=True,
                                        client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS)

    def ex(self, sql, params=None):
        cur = self.conn.cursor()
        cur.execute(sql, params) if params is not None else cur.execute(sql)
        try:
            return cur.fetchall()
        except Exception:
            return None

    def many(self, sql, rows):
        cur = self.conn.cursor()
        if self.engine == "postgres":
            from psycopg2.extras import execute_values
            execute_values(cur, sql.replace("VALUES ()", "VALUES %s"), rows, page_size=2000)
        else:
            ph = ",".join([self.ph] * len(rows[0]))
            cur.executemany(sql.replace("VALUES ()", f"VALUES ({ph})"), rows)

    def batch(self, sql):
        cur = self.conn.cursor()
        cur.execute(sql)
        if self.engine in ("mysql", "mariadb"):
            while cur.nextset():
                pass

    def begin(self):
        self.ex("START TRANSACTION" if self.engine in ("mysql", "mariadb") else "BEGIN")

    def rollback(self):
        self.ex("ROLLBACK")


# ---------------------------------------------------------------- counters
def pg_tab(db):
    return {r[0]: tuple(int(x) for x in r[1:]) for r in db.ex(
        "SELECT relname, n_tup_ins+n_tup_upd+n_tup_del, seq_scan, seq_tup_read, coalesce(idx_scan,0), "
        "coalesce(idx_tup_fetch,0) FROM pg_stat_xact_user_tables")}


MYSQL_STATUS = "SHOW SESSION STATUS WHERE Variable_name LIKE 'Handler%%' OR Variable_name LIKE 'Innodb_rows%%'"


def counters_start(db: DB):
    if db.engine == "sqlite":
        st = {"vm": 0}

        def prog():
            st["vm"] += 1
            return 0
        db._st = st
        db.conn.set_progress_handler(prog, 1)
        return {"changes": db.conn.total_changes}
    if db.engine == "postgres":
        db.ex("SELECT pg_stat_statements_reset()")
        return {"t": pg_tab(db), "f": int(db.ex("SELECT coalesce(sum(calls),0) FROM pg_stat_xact_user_functions")[0][0])}
    res = {"h": dict(db.ex(MYSQL_STATUS))}
    if db.engine == "mysql":
        res["ps"] = mysql_ps(db)
    return res


def mysql_ps(db):
    r = db.ex("SELECT COUNT_STAR FROM performance_schema.events_statements_summary_by_thread_by_event_name "
              "WHERE THREAD_ID = PS_CURRENT_THREAD_ID() AND EVENT_NAME = 'statement/sp/stmt'")
    return int(r[0][0]) if r else 0


def counters_end(db: DB, start, base_tables):
    if db.engine == "sqlite":
        db.conn.set_progress_handler(None, 1)
        return {"vm_ops": db._st["vm"], "rows_written": db.conn.total_changes - start["changes"]}
    if db.engine == "postgres":
        t1, t0 = pg_tab(db), start["t"]
        t = [(k,) + tuple(a - b for a, b in zip(v, t0.get(k, (0,) * 5))) for k, v in t1.items()]
        res = {"fn_calls": int(db.ex("SELECT coalesce(sum(calls),0) FROM pg_stat_xact_user_functions")[0][0]) - start["f"]}
        for k, idx in (("rows_written", 1), ("seq_scans", 2), ("seq_rows_read", 3), ("idx_scans", 4), ("idx_rows", 5)):
            res[k] = sum(r[idx] for r in t)
            res[k + "_mv"] = sum(r[idx] for r in t if r[0] not in base_tables)
        res["locks_held"] = int(db.ex("SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid()")[0][0])
        ps = db.ex("SELECT coalesce(sum(calls) FILTER (WHERE NOT toplevel),0), coalesce(sum(shared_blks_hit+shared_blks_read),0) "
                   "FROM pg_stat_statements WHERE query NOT LIKE '%%pg_stat%%'")
        res["nested_stmts"], res["blks"] = int(ps[0][0]), int(ps[0][1])
        return res
    h1 = dict(db.ex(MYSQL_STATUS))
    d = {k: int(h1[k]) - int(start["h"].get(k, 0)) for k in h1}
    res = {k: v for k, v in d.items() if v and k.startswith("Handler_")
           and k not in ("Handler_commit", "Handler_external_lock", "Handler_prepare")}
    tr = db.ex("SELECT trx_rows_locked, trx_rows_modified, trx_lock_structs FROM information_schema.INNODB_TRX "
               "WHERE trx_mysql_thread_id = CONNECTION_ID()")
    if tr:
        res.update(rows_locked=int(tr[0][0]), rows_modified=int(tr[0][1]), lock_structs=int(tr[0][2]))
    if db.engine == "mysql":
        res["trigger_stmts"] = mysql_ps(db) - start["ps"]
    return res


# ---------------------------------------------------------------- workload
def phases(db: DB, view: str, main: str, cols, maxid: int, upd_val: str, upd_key: str, G, scale):
    rnd = random.Random(42)
    ph = db.ph
    over = " OVERRIDING SYSTEM VALUE" if db.engine == "postgres" and view.startswith("views_per") else ""
    ins_sql = f"INSERT INTO {main} ({', '.join(cols)}){over} VALUES ({', '.join([ph] * len(cols))})"

    def row(i):
        return tuple(col_value(c, i, G, scale, db.engine, main) for c in cols)

    def batch(stmts):
        db.batch(";\n".join(stmts))

    def run_ins1():
        if db.engine != "sqlite":
            return batch([f"INSERT INTO {main} ({', '.join(cols)}){over} VALUES ({', '.join(lit(v) for v in row(maxid + 1 + j))})"
                          for j in range(K)])
        for j in range(K):
            db.ex(ins_sql, row(maxid + 1 + j))

    def run_insN():
        rows = [row(maxid + 1 + j) for j in range(N)]
        vals = ", ".join("(" + ", ".join(lit(v) for v in r) + ")" for r in rows)
        db.ex(f"INSERT INTO {main} ({', '.join(cols)}){over} VALUES {vals}")

    ids = [rnd.randint(1, maxid) for _ in range(K)]
    lo = rnd.randint(1, maxid - N)

    def one(stmt):
        def f():
            if db.engine != "sqlite":
                return batch([stmt + f" WHERE id = {i}" for i in ids])
            for i in ids:
                db.ex(stmt + f" WHERE id = {ph}", (i,))
        return f

    def literal(stmt):
        def f():
            for i in ids:
                db.ex(stmt + f" WHERE id = {i}")
        return f

    def many(stmt):
        return lambda: db.ex(stmt + f" WHERE id BETWEEN {lo} AND {lo + N - 1}")

    P = [("ins1", run_ins1, K), ("insN", run_insN, N),
         ("updv1", one(f"UPDATE {main} SET {upd_val}"), K)]
    if db.engine == "sqlite":
        P.append(("updv1lit", literal(f"UPDATE {main} SET {upd_val}"), K))
    P += [("updvN", many(f"UPDATE {main} SET {upd_val}"), N),
          ("updk1", one(f"UPDATE {main} SET {upd_key}"), K), ("updkN", many(f"UPDATE {main} SET {upd_key}"), N),
          ("updo1", one(f"UPDATE {main} SET note = 'y'"), K), ("updoN", many(f"UPDATE {main} SET note = 'y'"), N),
          ("del1", one(f"DELETE FROM {main}"), K), ("delN", many(f"DELETE FROM {main}"), N)]
    return P


def explain(db: DB, sql: str) -> str:
    if db.engine == "sqlite":
        return " | ".join(r[3] for r in db.ex("EXPLAIN QUERY PLAN " + sql))
    if db.engine == "postgres":
        return " | ".join(r[0].strip() for r in db.ex("EXPLAIN (COSTS OFF) " + sql))
    return " | ".join(f"{r[2]}:{r[3]}:{r[5]}:{r[9]}" for r in db.ex("EXPLAIN " + sql))


def sql_lit(x):
    return f"'{x}'" if isinstance(x, (str, dt.date, dt.datetime)) else repr(x)


def read_path(db: DB, view: str):
    key = KEYCOL.get(view, "page")
    keys = sorted({r[0] for r in db.ex(f"SELECT {key} FROM {view}") if r[0] is not None})
    if not keys:
        return {}
    rnd = random.Random(7)
    pts = [(keys[rnd.randrange(len(keys))],) for _ in range(300)]
    rgs = [(keys[i], keys[min(len(keys) - 1, i + 10)]) for i in (rnd.randrange(len(keys)) for _ in range(100))]
    res = {}
    for name, q, args in (("point", f"SELECT * FROM {view} WHERE {key} = {{}}", pts),
                          ("range", f"SELECT * FROM {view} WHERE {key} BETWEEN {{}} AND {{}}", rgs)):
        stmts = [q.format(*map(sql_lit, a)) for a in args]
        t0 = time.perf_counter()
        if db.engine == "sqlite":
            for st in stmts:
                db.ex(st)
        else:
            db.batch(";\n".join(stmts))
        res[name + "_us"] = round((time.perf_counter() - t0) / len(args) * 1e6, 1)
        res[name + "_plan"] = explain(db, stmts[0])[:400]
    return res


def load(db: DB, view: str, scale: int, variant: str):
    ex, eng = EX[view], ENG[db.engine]
    main, upd_val, upd_key = SPEC[view]
    if upd_val == "@viewed_at":
        upd_val = viewed_at_upd(db.engine)
    G = max(1, scale // 100)
    sizes = table_sizes(view, scale)
    base, maincols = set(), None
    for name, cols, stmt in split_tables(ex.schema_sql(eng)):
        if name == main:
            stmt = re.sub(r"\n\)( STRICT)?$", r",\n    note TEXT\n)\1", stmt)
            cols = cols + ["note"]
            maincols = cols
        if db.engine in ("mysql", "mariadb") and os.environ.get("EFFB_TEXT_AS_VARCHAR", "1") == "1":
            # The showcase pages compile TEXT keys to VARCHAR(191) stores; a live TEXT key fails (1170) or falls back.
            stmt = re.sub(r"\bTEXT\b", "VARCHAR(191)", stmt)
        db.ex(stmt)
        if not name:
            continue
        base.add(name)
        n = sizes.get(name, scale)
        over = " OVERRIDING SYSTEM VALUE" if db.engine == "postgres" and "GENERATED ALWAYS" in stmt else ""
        if db.engine == "sqlite":
            db.ex("BEGIN")
        rows = [tuple(col_value(c, i, G, scale, db.engine, name) for c in cols) for i in range(1, n + 1)]
        db.many(f"INSERT INTO {name} ({', '.join(cols)}){over} VALUES ()", rows)
        if db.engine == "sqlite":
            db.ex("COMMIT")
    if db.engine in ("postgres", "sqlite"):
        db.ex("ANALYZE")
    else:
        for b in base:
            db.ex(f"ANALYZE TABLE {b}")
    reg = 0.0
    if variant == "generated" or variant.startswith("abl:"):
        t0 = time.perf_counter()
        if db.engine == "sqlite":
            ms.MaterializedViewManager.configure_sqlite_connection(db.conn)
        m = ms.MaterializedViewManager(db.conn, dialect=eng.engine_version if db.engine != "sqlite" else None,
                                       accept_limitations=list(eng.accepted_limitations) or None)
        m.register_view(view_sql(ex, eng, db.engine))
        reg = time.perf_counter() - t0
        if variant.startswith("abl:"):
            sys.path.insert(0, HERE)
            import ablations
            print(view, ablations.apply(db, view, variant[4:].split("+")), file=sys.stderr)
    elif variant == "none":
        db.ex(view_sql(ex, eng, db.engine).rstrip(";"))
    elif variant == "hand":
        script = open(os.path.join(HERE, "hand", db.engine, view + ".sql")).read()
        if db.engine == "sqlite":
            db.conn.executescript(script)
        else:
            for stmt in [x for x in script.split("\n$$\n") if x.strip()]:
                db.ex(stmt)
    if db.engine == "sqlite":
        db.ex("PRAGMA recursive_triggers = ON")
    return main, maincols, sizes.get(main, scale), upd_val, upd_key, G, base, reg


def run(engine, dsn, scale, variant, views, out):
    with open(out, "a") as fh:
        for view in views:
            db = DB(engine, dsn, f"effb_{os.getpid()}")
            main, cols, maxid, upd_val, upd_key, G, base, reg = load(db, view, scale, variant)
            fh.write(json.dumps({"engine": engine, "view": view, "scale": scale, "variant": variant,
                                 "phase": "read", "read": read_path(db, view)}) + "\n")
            skip_rest = False
            for name, fn, rows in phases(db, view, main, cols, maxid, upd_val, upd_key, G, scale):
                if skip_rest:
                    continue
                times, cnt, err = [], None, None
                for rep in range(REPS):
                    counting = rep == REPS - 1
                    db.begin()
                    if counting:
                        st = counters_start(db)
                    t0 = time.perf_counter()
                    try:
                        fn()
                    except Exception as e:  # record, do not hide
                        err = f"{type(e).__name__}: {e}"[:200]
                    el = time.perf_counter() - t0
                    if counting:
                        cnt = counters_end(db, st, base)
                        if ORACLE and variant != "none" and not err:
                            mv = sorted(map(repr, db.ex(f"SELECT * FROM {view}")))
                            live = sorted(map(repr, db.ex(view_sql(EX[view], ENG[engine], engine).split(' AS', 1)[1].strip().rstrip(';') if engine in ('mysql', 'mariadb') and view in ('customer_order_stats', 'department_names') else EX[view].select_sql_for(ENG[engine]))))
                            cnt["oracle"] = "ok" if mv == live else f"MISMATCH mv={len(mv)} live={len(live)}"
                    else:
                        times.append(el)
                    db.rollback()
                    if err or (not counting and el > SLOW):
                        break
                rec = {"engine": engine, "view": view, "scale": scale, "variant": variant, "phase": name,
                       "rows": rows, "us_per_row": round(statistics.median(times) / rows * 1e6, 2) if times else None,
                       "counters": cnt, "err": err, "reg_s": round(reg, 2)}
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                # A view whose maintenance costs > VIEWSKIP us/row (O(table) per row) is characterised by one phase.
                if rec["us_per_row"] and rec["us_per_row"] > VIEWSKIP:
                    skip_rest = True
            db.conn.close()
            if engine == "sqlite":
                for suf in ("", "-wal", "-shm"):
                    p = os.path.join(dsn, db.dbname + ".db" + suf)
                    if os.path.exists(p):
                        os.remove(p)


if __name__ == "__main__":
    engine, dsn, scale, variant, views, out = sys.argv[1:7]
    run(engine, dsn, int(scale), variant, list(EX) if views == "all" else views.split(","), out)
