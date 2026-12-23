# MySQL 8.4: GROUP BY a TEXT column (showcase 02 schema) -- live registration vs showcase
import sys, warnings, pymysql, os
WT = os.environ.get("MATVIEW_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")); sys.path[:0] = [WT]
import matview as ms
port = int(sys.argv[1]); coll = sys.argv[2]
c = pymysql.connect(host="127.0.0.1", port=port, user="root", password="password", autocommit=True)
cur = c.cursor(); cur.execute("DROP DATABASE IF EXISTS effb_tk"); cur.execute(f"CREATE DATABASE effb_tk COLLATE {coll}"); c.select_db("effb_tk")
cur.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, sensor TEXT NOT NULL, value INTEGER)")
with warnings.catch_warnings(record=True) as w:
    warnings.simplefilter("always")
    try:
        p = ms.MaterializedViewManager(c, dialect="mysql:8.4", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]).register_view(
            "CREATE VIEW sensor_range AS SELECT sensor, COUNT(*) AS readings, MIN(value) AS lowest FROM readings GROUP BY sensor")
        cur.execute("SHOW CREATE TABLE __matview_store_sensor_range")
        print(coll, "registered:", p.strategy, cur.fetchone()[1].split("(", 1)[1][:120].replace("\n", " "))
    except Exception as e:
        print(coll, "FAILED:", type(e).__name__, str(e)[:150])
    print("  codes:", sorted({str(x.message)[1:30] for x in w if str(x.message).startswith("[")}))
cur.execute("DROP DATABASE effb_tk")
