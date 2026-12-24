"""A stored function can read tables the view text never names (SQLQ-0002).

Native MySQL/MariaDB tests (``MYSQL_DSN``). The declared SQL data access of a
stored function (NO SQL, CONTAINS SQL, READS SQL DATA, MODIFIES SQL DATA) is
advisory: the server does not enforce it for reads, so a function declared NO
SQL may SELECT from a table, and no trigger on that table would refresh the
view. Registration therefore refuses every view that calls a stored function
(the declaration proves nothing, and a full refresh would not help: nothing
watches the hidden table), and a view that names the table itself (the
remedy) registers and equals the live view. The oracle is a read of the live
view on the same server state after DML on the hidden table and the base.
"""

from __future__ import annotations

import os
import unittest
import uuid
import warnings
from collections import Counter
from typing import Any, List, Tuple

from matview_sync import MaterializedViewManager, UnsupportedMaterializedViewError

_CHARACTERISTICS = ("NO SQL", "CONTAINS SQL", "READS SQL DATA", "MODIFIES SQL DATA")
_REASON = "a stored function is called"
_REMEDY = "inline the function body into the view"


def _snapshot(cur: Any, sql: str) -> Tuple[Counter, Tuple[Any, ...]]:
    """The rows (a multiset: row multiplicity counts, order does not) and the
    result column types of ``sql``."""
    cur.execute(sql)
    types = tuple((d[0], d[1]) for d in cur.description)
    return Counter(tuple(r) for r in cur.fetchall()), types


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
class StoredFunctionDependencyTests(unittest.TestCase):
    def setUp(self) -> None:
        from urllib.parse import urlparse

        import pymysql

        p = urlparse(os.environ["MYSQL_DSN"])
        self.conn = pymysql.connect(
            host=p.hostname or "127.0.0.1", port=p.port or 3306, user=p.username or "root",
            password=p.password or "", database=p.path.lstrip("/") or None, autocommit=False,
        )
        cur = self.conn.cursor()
        self.database = f"sqlq2_{uuid.uuid4().hex[:8]}"
        cur.execute(f"CREATE DATABASE {self.database}")
        cur.execute(f"USE {self.database}")
        cur.execute("CREATE TABLE base (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
        cur.execute("CREATE TABLE hidden (id INTEGER PRIMARY KEY, k INTEGER)")
        cur.executemany("INSERT INTO base VALUES (%s, %s, %s)", [(1, 1, 10), (2, 1, 20), (3, 2, 30)])
        cur.execute("INSERT INTO hidden VALUES (1, 100)")
        self.conn.commit()
        self.manager = MaterializedViewManager(self.conn, ignore_limitations=True)
        self._rounds = 0

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.cursor().execute(f"DROP DATABASE IF EXISTS {self.database}")
        self.conn.commit()
        self.conn.close()

    # --- helpers ---------------------------------------------------------------

    def _register(self, name: str, select: str) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = self.manager.register_view(f"CREATE VIEW {name} AS {select}")
        self.conn.commit()
        return plan

    def _assert_refused(self, name: str, select: str) -> None:
        with self.assertRaises(UnsupportedMaterializedViewError) as caught:
            self._register(name, select)
        message = str(caught.exception)
        self.assertIn(_REASON, message)
        self.assertIn(_REMEDY, message)
        cur = self.conn.cursor()
        cur.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                    (self.database, name))
        self.assertEqual(cur.fetchone()[0], 0, f"a refused view {name} must leave no table behind")
        cur.execute("SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = %s", (self.database,))
        self.assertEqual(cur.fetchone()[0], 0, "a refused view must install no trigger")
        self.conn.rollback()

    def _assert_equals_live(self, name: str, select: str, context: str) -> None:
        cur = self.conn.cursor()
        mv = _snapshot(cur, f"SELECT * FROM {name}")
        live = _snapshot(cur, select)
        self.conn.commit()
        self.assertEqual(mv, live, f"{name} after {context}")

    def _assert_exact_under_dml(self, name: str, select: str) -> None:
        """The materialized view equals the live view after initial
        population and after every kind of write to the base and the hidden
        table, including a rolled-back one."""
        self._assert_equals_live(name, select, "initial population")
        self._rounds += 1
        h, b, rolled_back = (10 * self._rounds + i for i in (2, 4, 9))
        steps: List[str] = [
            f"INSERT INTO hidden VALUES ({h}, 200)",
            f"INSERT INTO base VALUES ({b}, 3, 40)",
            "UPDATE hidden SET k = k + 1",
            "UPDATE base SET v = v + 1 WHERE g = 1",
            f"DELETE FROM hidden WHERE id = {h}",
            f"DELETE FROM base WHERE id = {b}",
        ]
        for sql in steps:
            cur = self.conn.cursor()
            cur.execute(sql)
            self.conn.commit()
            self._assert_equals_live(name, select, sql)
        cur = self.conn.cursor()
        cur.execute(f"INSERT INTO hidden VALUES ({rolled_back}, 900)")
        self.conn.rollback()
        self._assert_equals_live(name, select, "rollback")

    def _create_function(self, name: str, characteristics: str, body: str = "(SELECT COUNT(*) FROM hidden)") -> None:
        self.conn.cursor().execute(f"CREATE FUNCTION {name}() RETURNS INT {characteristics} RETURN {body}")
        self.conn.commit()

    # --- the defect and its refusal ---------------------------------------------

    def test_any_declared_data_access_is_refused(self) -> None:
        """Whatever the declaration, a function that reads a table the view
        does not name is refused, and the live view does change with that
        table (so a materialized view over it would have gone stale)."""
        for characteristics in _CHARACTERISTICS:
            for determinism in ("DETERMINISTIC", "NOT DETERMINISTIC"):
                fn = f"f_{uuid.uuid4().hex[:8]}"
                with self.subTest(characteristics=characteristics, determinism=determinism):
                    self._create_function(fn, f"{determinism} {characteristics}")
                    select = f"SELECT id, v + {fn}() AS n FROM base"
                    cur = self.conn.cursor()
                    before = _snapshot(cur, select)
                    cur.execute("INSERT INTO hidden VALUES (50, 5)")
                    self.conn.commit()
                    self.assertNotEqual(before, _snapshot(cur, select), "the function must read the hidden table")
                    cur.execute("DELETE FROM hidden WHERE id = 50")
                    self.conn.commit()
                    self._assert_refused(f"mv_{fn}", select)

    def test_a_function_that_reads_no_table_is_refused_too(self) -> None:
        """Conservative: pure arithmetic cannot be told from a function whose
        declaration lies, so it is refused with the same remedy."""
        self._create_function("pure_add", "DETERMINISTIC NO SQL", "41 + 1")
        self._assert_refused("mv_pure", "SELECT id, pure_add() AS n FROM base")

    def test_qualified_call_and_aggregate_query_shapes_are_refused(self) -> None:
        self._create_function("hidden_count", "NO SQL")
        for i, select in enumerate((
            f"SELECT id, {self.database}.hidden_count() AS n FROM base",
            "SELECT g, SUM(v) + hidden_count() AS n FROM base GROUP BY g",
            "SELECT id FROM base WHERE v > hidden_count()",
            "SELECT COUNT(*) AS c, MAX(hidden_count()) AS m FROM base",
        )):
            with self.subTest(select=select):
                self._assert_refused(f"mv_shape{i}", select)

    def test_a_view_over_a_plain_view_that_calls_a_function_is_refused(self) -> None:
        """The materialized view's own text has no function call; the plain
        view it reads does."""
        self._create_function("hidden_count", "NO SQL")
        self.conn.cursor().execute("CREATE VIEW plain AS SELECT id, v + hidden_count() AS n FROM base")
        self.conn.cursor().execute("CREATE VIEW plain2 AS SELECT id, n FROM plain")
        self.conn.commit()
        self._assert_refused("mv_over_plain", "SELECT id, n FROM plain")
        self._assert_refused("mv_over_plain2", "SELECT id, n FROM plain2")
        self._assert_refused("mv_over_plain_join", "SELECT b.id, p.n FROM base b JOIN plain p ON p.id = b.id")

    # --- what stays registered -------------------------------------------------------

    def test_built_in_functions_register_and_are_exact(self) -> None:
        self.conn.cursor().execute("CREATE VIEW plain_builtin AS SELECT id, ABS(v - 25) AS d FROM base")
        self.conn.commit()
        for i, select in enumerate((
            "SELECT id, ABS(v - 25) + LENGTH('x') AS n, COALESCE(g, 0) AS g FROM base",
            "SELECT g, SUM(v) AS s, COUNT(*) AS c FROM base GROUP BY g",
            "SELECT id, d FROM plain_builtin",
        )):
            with self.subTest(select=select):
                name = f"mv_builtin{i}"
                self._register(name, select)
                self._assert_exact_under_dml(name, select)

    def test_a_stored_function_named_like_a_built_in_does_not_hide_the_built_in(self) -> None:
        """An unqualified call resolves to the built-in, so a view calling it
        needs no refusal (a stored function the view never calls is not a
        dependency)."""
        self._create_function("crc32", "DETERMINISTIC", "42")
        select = "SELECT id, CRC32(v) AS c FROM base"
        self._register("mv_crc", select)
        self._assert_exact_under_dml("mv_crc", select)

    # --- the remedy ---------------------------------------------------------------------

    def test_naming_the_table_in_the_view_registers_and_is_exact(self) -> None:
        """The remedy: inline the function body, or join the table. Each
        registers (where the function form was refused), and each equals the
        live view after writes to either table."""
        self._create_function("hidden_count", "NO SQL")
        self._assert_refused("mv_fn_form", "SELECT id, v + hidden_count() AS n FROM base")
        for i, select in enumerate((
            "SELECT id, v + (SELECT COUNT(*) FROM hidden) AS n FROM base",
            "SELECT b.id, b.v + h.c AS n FROM base b CROSS JOIN (SELECT COUNT(*) AS c FROM hidden) h",
        )):
            with self.subTest(select=select):
                name = f"mv_remedy{i}"
                self._register(name, select)
                self._assert_exact_under_dml(name, select)


if __name__ == "__main__":
    unittest.main()
