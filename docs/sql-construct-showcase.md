# SQL construct compilation showcase

This page connects representative SQL shapes to the maintenance strategy selected by
`matview`. It is a guide to the compiler's current behavior, not a promise that every
syntactically valid combination is supported on every engine. Registration is the
capability check: unsupported or non-exact shapes are refused unless the documented
limitation is explicitly accepted.

The public reader view preserves the columns, values, and result types of the original
view. Internal stores, keys, counters, and auxiliary tables are implementation details.

## Projections and row filters

```sql
CREATE VIEW active_accounts AS
SELECT id, email, created_at
FROM accounts
WHERE disabled = FALSE;
```

A single-table projection with a source primary key is maintained as a Z-set:
inserts add the projected row, deletes retract it, and updates retract the old
projection and add the new one. The filter is evaluated on both row images, so a
row entering or leaving the predicate is handled as an insert or delete. A
projection need not expose its source key; the key is retained internally for
maintenance.

`SELECT *` and `SELECT alias.*` on supported single-table shapes are expanded
against the source schema before compilation.

## Grouped aggregates

```sql
CREATE VIEW sales_by_region AS
SELECT region, COUNT(*) AS orders, SUM(amount) AS revenue,
       AVG(amount) AS average_order
FROM orders
WHERE status = 'paid'
GROUP BY region
HAVING COUNT(*) >= 2;
```

For supported single-table aggregate shapes, algebraic aggregates are maintained
from row deltas. Group creation and removal are part of the same maintenance
operation; a group disappears when its final qualifying row is retracted.
Nullable group keys use the engine-specific key strategy rather than assuming
that ordinary SQL equality treats NULLs as equal.

The compiler distinguishes aggregate state from public results. For example,
AVG is derived from sum and count where that representation is exact for the
target engine. HAVING is reflected in the reader projection; it does not change
which source rows contribute to the aggregate state.

## DISTINCT aggregates and filtered aggregates

```sql
CREATE VIEW product_metrics AS
SELECT category,
       COUNT(DISTINCT customer_id) AS customers,
       SUM(DISTINCT amount) FILTER (WHERE refunded = FALSE) AS net_distinct
FROM purchases
GROUP BY category;
```

DISTINCT aggregates require value reference counts in auxiliary storage: a value
contributes to the aggregate while its reference count is positive. FILTER
determines whether a source row contributes to that aggregate, independently
of other aggregates in the same SELECT list. The generated plan may therefore
combine ordinary group state with one or more auxiliary tables.

Exact support is engine- and expression-dependent. Consult the strategy
diagnostics and limitation list for the registered view rather than inferring
support from this schematic example.

## Joins

```sql
CREATE VIEW order_details AS
SELECT o.id, o.created_at, c.name AS customer_name
FROM orders AS o
JOIN customers AS c ON c.id = o.customer_id;
```

Join projections are maintained from changes to either source. The compiler
uses source keys and join lookup indexes to identify affected output rows.
Join aggregates and more complex join shapes can require a different strategy
or be refused; they should not be assumed to have the same cost as a
single-table projection.

A LEFT OUTER JOIN has an additional semantic obligation: when the last matching
right-side row disappears, the NULL-extended left row must appear, and when the
first match arrives it must disappear. Tier 1 incremental LEFT JOIN maintenance
is still roadmap work; do not treat the inner-join example above as evidence
that LEFT JOIN has the same support.

## UNION ALL

```sql
CREATE VIEW all_events AS
SELECT account_id, occurred_at, 'login' AS kind FROM logins
UNION ALL
SELECT account_id, occurred_at, 'purchase' AS kind FROM purchases;
```

UNION ALL preserves multiplicity. Maintenance must retain branch identity and
retract only the contribution from the branch whose source changed. It is not
equivalent to UNION: duplicate elimination would require separate semantics
and state.

## Windows and ordered results

```sql
CREATE VIEW ranked_orders AS
SELECT customer_id, id, amount,
       ROW_NUMBER() OVER (
           PARTITION BY customer_id ORDER BY amount DESC, id
       ) AS position
FROM orders;
```

A window result can change for several rows in the affected partition after
one source mutation. The roadmap tracks partition-scoped Tier 2 maintenance;
until that strategy is available for a particular shape, registration may use
a full refresh or refuse the view. Do not assume a window expression is
maintained with per-row constant work.

## CTEs, derived tables, and scalar subqueries

```sql
CREATE VIEW large_customers AS
WITH totals AS (
    SELECT customer_id, SUM(amount) AS total
    FROM orders
    GROUP BY customer_id
)
SELECT c.id, totals.total
FROM customers AS c
JOIN totals ON totals.customer_id = c.id
WHERE totals.total > 1000;
```

These constructs can be valid SQL without being incrementally maintainable by
the current algebraic compiler. The planner may route a supported shape to an
exact full refresh of the original query. A full refresh is more expensive but
does not approximate the original SELECT. Diagnostics identify the selected
strategy and the reason for a fallback.

## Aggregates with order-sensitive floating-point behavior

Floating-point SUM/AVG and variance-family aggregates can depend on row
processing order. Reassociating additions or retracting a value algebraically
can produce a different bit pattern from executing the original query. The
default contract is exact equality, not a numeric tolerance. Such shapes are
refused unless the specific documented best-effort limitation is explicitly
accepted; acceptance is not an exactness guarantee.

## How to verify a shape

1. Register the original `CREATE VIEW` against the target engine and version.
2. Inspect the returned strategy, limitations, and diagnostics. Do not infer
   the strategy from the SQL syntax alone.
3. Compare the public materialized view with the original SELECT on the same
   native database after initial population and after INSERT, UPDATE, DELETE,
   rollback, and relevant concurrent writes.
4. Include NULLs, duplicate rows, boundary values, and changes that move rows
   between groups or join matches.
5. Check public column order, values, NULL behavior, and result types, not only
   the contents of internal backing tables.

The repository's test modules and CI matrix are the authoritative record of
which engine/version combinations are exercised. See
[Testing and contributing](../README.md#testing-and-contributing),
[Supported SQL and refusals](../README.md#supported-sql-and-refusals), and the
[prioritized roadmap](../TODO.md).
