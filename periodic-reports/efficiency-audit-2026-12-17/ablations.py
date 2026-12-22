"""Targeted edits of the generated objects, one per suspected waste, applied after
registration.  Each asserts that its edit matched, so a silent no-op cannot pass
as a measurement, and returns what it changed."""
from __future__ import annotations

import re


def apply(db, view, names):
    return [f"{n}: " + ABL[n](db, view) for n in names]


# --------------------------------------------------------------------- SQLite
def _sqlite_triggers(db):
    return db.ex("SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'")


def sq_noprobe(db, view):
    n = 0
    for name, tbl, sql in _sqlite_triggers(db):
        if re.search(r"_b[iu]$", name) and "__matview_wp_" in sql:
            db.ex(f"DROP TRIGGER {name}")
            n += 1
    assert n, "no probe trigger"
    return f"dropped {n} recursive_triggers probe triggers"


def sq_probe_of_pk(db, view):
    n = 0
    for name, tbl, sql in _sqlite_triggers(db):
        if name.endswith("_bu") and "__matview_wp_" in sql:
            pk = [r[1] for r in db.ex(f"PRAGMA table_info({tbl})") if r[5]]
            new = sql.replace(f"BEFORE UPDATE ON {tbl}", f"BEFORE UPDATE OF {', '.join(pk)} ON {tbl}", 1)
            assert new != sql
            db.ex(f"DROP TRIGGER {name}")
            db.ex(new)
            n += 1
    assert n
    return f"{n} BEFORE UPDATE probes limited to UPDATE OF <primary key>"


# ---------------------------------------------------------------- MySQL/MariaDB
def _mysql_triggers(db):
    return db.ex("SELECT TRIGGER_NAME, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_TIMING, ACTION_STATEMENT "
                 "FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()")


def _mysql_replace(db, name, ev, tbl, timing, body):
    db.ex(f"DROP TRIGGER {name}")
    db.ex(f"CREATE TRIGGER {name} {timing} {ev} ON {tbl} FOR EACH ROW {body}")


PROBE_RE = re.compile(r"DO \(\s*SELECT 1\s*FROM\s*`[^`]+`\s*AS `mv1 temporary table hides[^`]*`,\s*`[^`]+`\s*AS "
                      r"`mv2 temporary table hides[^`]*`\s*WHERE FALSE\s*\);", re.S)
MARIA_PROBE_RE = re.compile(r"IF EXISTS \(\s*SELECT 1\s*FROM information_schema\.TABLES.*?END IF;", re.S)
GUARD_RE = re.compile(r"IF \(\s*NOT \((?:[^()]|\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))*\)\s*\) THEN", re.S)


def my_noprobe(db, view):
    n = 0
    for name, ev, tbl, timing, body in _mysql_triggers(db):
        new, k = PROBE_RE.subn("", body)
        new, k2 = MARIA_PROBE_RE.subn("", new)
        if k + k2:
            _mysql_replace(db, name, ev, tbl, timing, new)
            n += k + k2
    assert n, "no probes found"
    return f"removed {n} temporary-table probes"


def my_guardfirst(db, view):
    """AFTER UPDATE: test the unchanged-row guard before running the probes."""
    n = 0
    for name, ev, tbl, timing, body in _mysql_triggers(db):
        if ev != "UPDATE":
            continue
        probes = PROBE_RE.findall(body) + MARIA_PROBE_RE.findall(body)
        m = GUARD_RE.search(body)
        if not probes or not m:
            continue
        guard = m.group(0)
        rest = PROBE_RE.sub("", MARIA_PROBE_RE.sub("", body)).replace(guard, "", 1).strip()
        assert rest.startswith("BEGIN") and rest.endswith("END"), rest[:80]
        inner = rest[len("BEGIN"):-len("END")].strip()
        # the guard's END IF closed the guarded block: drop one trailing END IF and re-wrap
        assert inner.endswith("END IF;"), inner[-60:]
        inner = inner[: -len("END IF;")]
        new = f"BEGIN {guard} {' '.join(probes)} {inner} END IF; END"
        _mysql_replace(db, name, ev, tbl, timing, new)
        n += 1
    assert n, "no UPDATE trigger with guard and probes"
    return f"{n} UPDATE triggers test the guard before the probes"


def my_onecmp(db, view):
    """Integer columns: compare with <=> only (CAST AS BINARY adds nothing for integers)."""
    n = 0
    for name, ev, tbl, timing, body in _mysql_triggers(db):
        ints = {r[0] for r in db.ex(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
            "AND DATA_TYPE IN ('int','bigint','smallint','tinyint','mediumint')", (tbl,))}
        new = body
        for c in ints:
            new, k = re.subn(rf"\(?CAST\(OLD\.{c} AS BINARY\) <=> CAST\(NEW\.{c} AS BINARY\)\s*AND OLD\.{c} <=> NEW\.{c}\)?",
                             f"(OLD.{c} <=> NEW.{c})", new)
            n += k
        if new != body:
            _mysql_replace(db, name, ev, tbl, timing, new)
    assert n
    return f"{n} integer comparisons reduced to one <=>"


def my_nolock(db, view):
    n = 0
    for name, ev, tbl, timing, body in _mysql_triggers(db):
        new, k = re.subn(r"\s*LOCK\s+IN\s+SHARE\s+MODE", "", body)
        if k:
            _mysql_replace(db, name, ev, tbl, timing, new)
            n += k
    assert n
    return f"removed {n} LOCK IN SHARE MODE clauses (measurement only: not proposed as safe)"


# ------------------------------------------------------------------ PostgreSQL
def pg_nobs(db, view):
    """Drop the BEFORE statement bracket triggers (cost of the GUC bookkeeping)."""
    rows = db.ex("SELECT tgname, tgrelid::regclass::text FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE '%%\\_bs'")
    for name, rel in rows:
        db.ex(f'DROP TRIGGER "{name}" ON {rel}')
    assert rows
    return f"dropped {len(rows)} BEFORE statement bracket triggers"


ABL = {f.__name__: f for f in (sq_noprobe, sq_probe_of_pk, my_noprobe, my_guardfirst, my_onecmp, my_nolock, pg_nobs)}
