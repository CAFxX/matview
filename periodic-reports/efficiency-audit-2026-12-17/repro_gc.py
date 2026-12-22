# MySQL 8.4: GROUP_CONCAT group longer than group_concat_max_len (default 1024): registration OK, writes fail with 1260.
import sys, warnings, os, pymysql
warnings.simplefilter("ignore")
sys.path[:0] = [os.environ.get("MATVIEW_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))]
import matview as ms
c = pymysql.connect(host="127.0.0.1", port=int(sys.argv[1]), user="root", password="password", autocommit=True)
cur = c.cursor(); cur.execute("DROP DATABASE IF EXISTS effb_gc"); cur.execute("CREATE DATABASE effb_gc"); c.select_db("effb_gc")
cur.execute("CREATE TABLE employees (id INT PRIMARY KEY, department_id INT NOT NULL, employee_name VARCHAR(100) NOT NULL)")
cur.execute("INSERT INTO employees VALUES " + ",".join(f"({i}, 1, 'employee-{i:05d}')" for i in range(1, 101)) + ", (101, 2, 'x')")
V = "SELECT department_id, GROUP_CONCAT(employee_name ORDER BY id SEPARATOR ', ') AS names FROM employees GROUP BY department_id"
ms.MaterializedViewManager(c, dialect=sys.argv[2], accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]).register_view("CREATE VIEW department_names AS " + V)
cur.execute("SELECT department_id, LENGTH(names) FROM department_names ORDER BY 1"); print("registered; stored lengths", cur.fetchall())
for stmt in ("UPDATE employees SET department_id = 1 WHERE id = 101", "UPDATE employees SET employee_name = 'y' WHERE id = 101"):
    try:
        cur.execute(stmt); print("OK  ", stmt)
    except Exception as e:
        print("FAIL", stmt, "->", e)
cur.execute("DROP DATABASE effb_gc")
