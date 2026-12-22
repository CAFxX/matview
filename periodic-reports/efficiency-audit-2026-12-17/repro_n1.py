# N1 soundness: UPDATE OR REPLACE that SETs no column of a UNIQUE/PK index never deletes a row
# (so a BEFORE UPDATE OF <unique-index columns> probe keeps the REPLACE guard), and does when it SETs one.
import sqlite3
c = sqlite3.connect(":memory:", isolation_level=None)
c.executescript("""
CREATE TABLE t (id INTEGER PRIMARY KEY, u TEXT UNIQUE, g TEXT, v INTEGER, note TEXT) STRICT;
CREATE INDEX t_partial ON t (g) WHERE v > 0;
CREATE TABLE log (op TEXT, id INTEGER);
CREATE TRIGGER t_ad AFTER DELETE ON t BEGIN INSERT INTO log VALUES ('del', OLD.id); END;
INSERT INTO t VALUES (1, 'a', 'x', 1, 'n'), (2, 'b', 'x', 2, 'n');
""")
for rt in (0, 1):
    c.execute(f"PRAGMA recursive_triggers = {rt}")
    for stmt in ("UPDATE OR REPLACE t SET g = 'y', v = 5, note = 'z' WHERE id = 1",   # no unique column in SET
                 "UPDATE OR REPLACE t SET u = 'b' WHERE id = 1",                      # unique column: deletes id 2
                 "UPDATE OR REPLACE t SET id = 2 WHERE id = 1"):                      # rowid: deletes the other row
        c.execute("BEGIN"); c.execute("DELETE FROM log")
        before = c.execute("SELECT count(*) FROM t").fetchone()[0]
        c.execute(stmt)
        after = c.execute("SELECT count(*) FROM t").fetchone()[0]
        print(f"recursive_triggers={rt} rows {before}->{after} delete-trigger-fired={c.execute('SELECT count(*) FROM log').fetchone()[0]} :: {stmt}")
        c.execute("ROLLBACK")
print("sqlite", sqlite3.sqlite_version)
