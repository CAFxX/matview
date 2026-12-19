"""Views with mixed-case output aliases over every maintenance strategy.

Shared by the offline guard in test_p1_quote_identifiers.py and the native run in
test_native_result_types.py; the mutation harness copies it (COPIED_FILES).
"""

# PostgreSQL views with mixed-case output aliases over every maintenance strategy, in two namings of
# (table, id, g, v, w, b, s): plain lower case, and quoted mixed case.
SWEEP_NAMINGS = {
    "plain": ("t", "id", "g", "v", "w", "b", "s"),
    "mixed": ('"Tab"', '"Id"', '"G"', '"Val"', '"Wide"', '"Flag"', '"Txt"'),
}
SWEEP_VIEWS = (
    'SELECT {G}, SUM({V}) AS "Total" FROM {T} GROUP BY {G}',
    'SELECT SUM({V}) AS "S" FROM {T}',
    'SELECT {G}, AVG({V}) AS "Mean", AVG({W}) AS "WMean" FROM {T} GROUP BY {G}',
    'SELECT {G}, SUM({W}) AS "WSum", SUM({V}) AS "total" FROM {T} GROUP BY {G}',
    'SELECT {G}, SUM(DISTINCT {V}) AS "Sd", COUNT(DISTINCT {V}) AS "Cd" FROM {T} GROUP BY {G}',
    'SELECT {G}, bool_and({B}) AS "AllB", bool_or({B}) AS "AnyB" FROM {T} GROUP BY {G}',
    'SELECT {G}, COUNT(*) AS "N", COUNT({V}) AS "Nv", MIN({V}) AS "Lo", MAX({V}) AS "Hi" FROM {T} GROUP BY {G}',
    'SELECT {G}, COUNT(*) AS "N", SUM({V}) AS "S" FROM {T} GROUP BY {G} HAVING SUM({V}) > 10',
    'WITH "Cte" AS (SELECT {ID}, {G}, {V} FROM {T}) SELECT {G}, SUM({V}) AS "Total" FROM "Cte" GROUP BY {G}',
    'SELECT {G} % 2 AS "Parity", SUM({V}) AS "Total", COUNT(*) AS "N" FROM {T} GROUP BY {G} % 2',
    'SELECT a.{G}, SUM(b.{V}) AS "Total", COUNT(*) AS "N" FROM {T} a JOIN {T} b ON a.{G} = b.{G} AND a.{ID} <= b.{ID} GROUP BY a.{G}',
    'SELECT {G} AS "K", SUM({V}) AS "Total" FROM {T} GROUP BY {G} UNION ALL SELECT {G}, SUM({W}) FROM {T} GROUP BY {G}',
    'SELECT {ID}, SUM({V}) OVER (PARTITION BY {G}) AS "W" FROM {T}',
    'SELECT DISTINCT {G} AS "K" FROM {T}',
    'SELECT {G} AS "K" FROM {T} UNION SELECT {V} FROM {T}',
    'SELECT {G} AS "K" FROM {T} EXCEPT SELECT {V} FROM {T}',
    'SELECT {G}, string_agg({S}, \',\' ORDER BY {ID}) AS "Names", array_agg({V} ORDER BY {ID}) AS "Vals" FROM {T} GROUP BY {G}',
    'SELECT {G}, SUM({V}) FILTER (WHERE {B}) AS "Fs", var_pop({V}) AS "Vp" FROM {T} GROUP BY {G}',
    'SELECT {ID}, COUNT(*) AS "N", concat({S}, \'x\') AS "C" FROM {T} GROUP BY {ID}',
)
SWEEP_DML = (
    "INSERT INTO {T} VALUES (7, 1, 5, 50, TRUE, 'q'), (8, 4, NULL, NULL, NULL, NULL)",
    "UPDATE {T} SET {V} = {V} + 100 WHERE {ID} IN (1, 4)",
    "UPDATE {T} SET {G} = {G} + 1 WHERE {ID} IN (2, 5)",
    "UPDATE {T} SET {B} = NOT {B}, {W} = {W} * 2",
    "DELETE FROM {T} WHERE {ID} IN (3, 8)",
    "DELETE FROM {T}",
    "INSERT INTO {T} VALUES (1, 1, 1, 1, TRUE, 'z')",
)
