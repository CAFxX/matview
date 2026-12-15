# Definer-rights maintenance (design)

Status: proposal. Owner decision of 2026-12-15: maintenance runs with the registrar's rights (the definer or
owner), so writers to the base tables need no access to matview-owned tables, and maintenance cannot be subverted
through the writer's privileges, `search_path` or session settings. Base: master `48e8902d`. No production change
here. Section 5 records the owner's decisions of 2026-12-15. Revised after the independent review of PR 457, whose
reproductions are cited as rv457.

## 0. Summary

- **PostgreSQL needs a pg_catalog-only path before it can run as the definer.** Today's pin (`pg_temp` last)
  protects tables only. A function or operator in a path schema that W or O can create in hijacks a generated call
  (rv457: a writer-created `public.lower(varchar)` beats `pg_catalog.lower(text)`, MV `pwned|2` against live
  `hello|2`). That is already a wrong result on master, tracked and fixed separately. Under `SECURITY DEFINER` the
  same code would run as R. So definer rights need `search_path = pg_catalog, pg_temp`, with every other object
  schema-qualified, which the engine-qualified canonical text of M4 S4 provides. Then `SECURITY DEFINER`,
  `SET row_security = off`, `REVOKE EXECUTE ... FROM PUBLIC` and the owner check follow. Measured on PG 18, definer
  rights cost nothing over today, because a function with a `SET` clause already goes through the same call wrapper
  (section 4.4).
- **MySQL and MariaDB triggers already run as their DEFINER**, which is the registrar. Writers need only DML on the
  base tables (measured). What is missing is protection from the writer's session: the bulk bypass flag, unpinned
  session settings, temporary tables on MariaDB before 11.2, and definer accounts that are dropped or renamed.
- **SQLite has no privilege model**, so there is nothing to change. An authorizer installed on the writer's
  connection is application code (TODO.md, the SQLite analogue under the RLS P0).
- **Sequencing:** M4 keeps the code generators and templates and replaces what feeds them (M4 design, section 0).
  The privilege attributes live in `dialects/templates.py`, `dialects/pg_statement.py` and the lifecycle in
  `manager.py`, outside what S4-S6 replace. So drift, registration checks and qualification of matview's own names
  go now. PostgreSQL `SECURITY DEFINER` goes with or after S4, and the MySQL/MariaDB trigger-body changes after S5
  (section 4).
- **New risk introduced by definer rights, and its mitigation:** a function the view calls that is owned by a less
  trusted role runs with the registrar's rights. This is shown natively on PG 15, 18 and 19 and on every MySQL and
  MariaDB version tested, including a MySQL routine recreated as `SQL SECURITY INVOKER` after registration (rv457).
  Registration refuses every routine not owned by R, and drift re-checks (sections 1.3, 2.1, 2.2).

## 1. Threat model

Actors: **R**, the registrar and definer, which owns the matview objects. **W**, a writer with DML on base tables.
**D**, a reader granted SELECT on a materialized view. **O**, another role that can create functions or tables in
a schema or database the view touches. Superusers and DBAs are trusted.

### 1.1 Today versus after

| What | Today, PostgreSQL | Today, MySQL/MariaDB | After (all server engines) |
|---|---|---|---|
| W needs grants on MV, aux, catalog and lock tables | yes: writes fail without them (E1b) | no: triggers run as DEFINER (M1) | no (E1, M1) |
| W can corrupt or read the MV directly | yes, through those grants | no, unless broad grants (`GRANT ALL ON db.*`) cover it | no, unless W is a member of R or holds schema- or database-wide grants; reported by drift (1.3) |
| Recomputes and full refresh read base rows as | W (RLS P0, refused since PR 446) | R | R |
| W's `search_path` or temp tables redirect a table name | no (pinned, `pg_temp` last; E3b, E3c) | temp tables: fails the write (guard); MariaDB < 11.2 silent (M3) | no, kept and drift-checked |
| A function or operator name resolves to one W or O created in a path schema | **yes**, wrong result (rv457, `public.lower(varchar)`) | n/a (routines are qualified by database) | no: path `pg_catalog, pg_temp`, every other object qualified |
| W disables maintenance through session state | `matview.s3_<oid>` GUC is W-settable (E7) | `@__matview_skip_triggers` plus `GET_LOCK` (M2) | no: state only R can write |
| W's session settings change maintenance results | pinned path only | `time_zone`, `div_precision_increment`, `group_concat_max_len` are W's (M1) | pinned to the registration values |
| A function in the view owned by O runs as | W (O can escalate to W) | R if `SQL SECURITY INVOKER` (M6), also after O recreates a DEFINER routine as INVOKER (rv457) | refused unless owned by R |
| Definer account dropped or renamed | impossible: `DROP ROLE` fails while R owns objects (E9) | every write fails with 1449/1446, and drift says ok (M7) | drift reports `definer_invalid` |
| Error text from maintenance reaching W | W's own rights | R's rights | R's rights: residual (1.3) |

### 1.2 What definer rights fixes

- **CON-F3** (TODO.md, line 237): writers need no grants on matview internals. Users revoke the ones they
  granted, and drift reports any write grant on a `__matview_*` object to a role other than R.
- **The RLS P0 class** (TODO.md, lines 7-10 and 358): recomputes read the same rows as the live view read by R. With
  `row_security = off` pinned on every function, any policy that would filter R raises
  `query would be affected by row-level security policy` instead of silently computing from a subset (E4b, E4c,
  E4e). This also closes the window between an `ENABLE ROW LEVEL SECURITY` after registration and the next
  `--check-drift`, without the `row_security_active(t)` query per statement that TODO.md line 8 proposed.
- **The oracle becomes exact by construction:** the live view read by R. A full refresh of the original query, run
  as R, is that read.

### 1.3 What definer rights introduces (residuals)

- **Escalation through called functions.** pg_depend records only the functions a view calls directly. A trusted
  function that calls another function or an operator by name, through its own `search_path`, is not covered.
  Mitigation: the owner check (section 2.1), with the rest documented as a residual.
- **Members of R and broad grants.** Members of R inherit its ownership rights: they can alter, drop or write the MV,
  its functions and its triggers. A login that runs `SET ROLE R` before registering is a member by construction. On
  MySQL/MariaDB the common `GRANT ALL ON db.*` covers `__matview_*`, ALTER ROUTINE and TRIGGER. ACL-based drift on
  matview's objects does not see either case. Registration and drift therefore report R's members
  (`pg_auth_members`) and the schema- and database-level grants to other roles (PG: CREATE on the matview schema
  and default privileges; MySQL: `SCHEMA_PRIVILEGES`, visible in full only to an account that can read `mysql.*`).
  Such roles are trusted as R, and the documentation says so.
- **Error detail leaks values computed with R's rights.** E6: W's write failed with
  `DETAIL: Failing row contains (1, 5000, 5)`, a row of the MV that includes a count over rows W cannot read.
  matview adds no CHECK constraints to its tables, and its own NOT NULL and PRIMARY KEY violations would be bugs.
  Wrapping each statement in an exception block would cost a subtransaction per statement. Decided: accepted as a
  documented residual (decision 5.6).
- **Blast radius.** If R is a superuser, any hijack runs as superuser. Refused by default (decision 5.1).
- **Disclosure to readers.** The MV holds what R sees. Granting SELECT on it discloses that, exactly as a plain
  PostgreSQL view owned by R (not `security_invoker`) or a MySQL `SQL SECURITY DEFINER` view would. GUIDE.md must say
  so.

## 2. Per-engine design

### 2.1 PostgreSQL 15-19

**Generated objects.** Every function that reads or writes a table carries:
`SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET row_security = off`. These are the trigger functions,
the bracket, reconcile and truncate functions.

**Name resolution.** `pg_temp` last keeps temporary tables out, but functions, operators and types resolve by best
match across every path schema. An exact match in a later schema beats a `pg_catalog` candidate that needs an
implicit cast, even with `pg_catalog` first (rv457). Today's pin (the registering connection's effective schemas)
therefore lets anyone with CREATE in one of them redirect an unqualified call. On PG 15+ that includes the database
owner in `public`, and everyone after `GRANT CREATE ON SCHEMA public TO PUBLIC`. The design requires every generated
statement to be valid under `pg_catalog, pg_temp`:
- matview's own calls are written `pg_catalog.f(...)` and its own tables schema-qualified (codegen of its own names,
  doable now);
- user expressions come from the canonical text the engine prints under that path (`pg_get_viewdef` of the bind
  view). It qualifies every non-`pg_catalog` function, type and operator (`OPERATOR(s.op)`). This is
  `spec_from_bound` in M4 S4, so no Python resolution is added (Binding model freeze).

The alternative, refusing registration when a role other than R has CREATE on a schema of the path, over-refuses
the default PG 15+ setup. `public` belongs to `pg_database_owner`, so every registrar that is not the database owner
would be refused. It is rejected. Pure helpers (`_pg_key_text_fn`, which is IMMUTABLE and
reads only catalogs) stay invoker. Every function gets `REVOKE EXECUTE ... FROM PUBLIC`. A trigger fires its
function without EXECUTE or USAGE on the function's schema (E1), and a non-trigger helper such as
`pg_reconcile_function` must not be callable by W. Objects are owned by `current_user` at registration.

**Per-transaction state.** `matview.s3_<oid>` (bracket depth, mask, sequence) is a custom GUC that any session can set
(E7). With definer rights it must not decide what maintenance does. Two options, to measure in slice P3:
- (a) A temporary table that the definer function creates. W cannot read, write or drop it (E7). W can pre-create one
  of the same name, so the function must check that `pg_class.relowner` is R. It is still not tamper-proof: a
  `DISCARD TEMP` inside the bracketed transaction removes it, and the function silently recreates fresh state
  (rv457, PG 18). Usable only if missing state in the middle of a bracket fails closed.
- (b) Keep the GUC as a hint only, and verify it against a row in an R-owned UNLOGGED table keyed by
  `(pg_backend_pid(), txid_current())`.

(a) costs a catalog insert per session. (b) costs a row write per bracketed transaction. Both stay within the tier
the strategy already declares. **Recommended: (b).** (a) needs a second fail-closed mechanism to be safe.

**Registration checks.** Each refusal names the reason and the remedy, and a test registers the remedy.
- R is a superuser. Refused by default (`SUPERUSER_DEFINER`, opt-in code), with the remedy "register as a dedicated
  non-superuser role" (decision 5.1).
- R lacks TRIGGER (or ownership) on a source, SELECT on a column the view reads, USAGE on a source schema, or CREATE
  on the target schema. Refused, naming the `GRANT` (E2).
- **Foreign owner** (new): a non-built-in function, operator or aggregate the bound view depends on, reported by
  the engine (`BoundView.functions`, pg_depend through pg_rewrite), whose owner is not R. Refused, with the remedy
  `ALTER FUNCTION ... OWNER TO <R>` or "inline the expression" (decision 5.3). Objects owned by a superuser
  (built-ins and members of extensions it installed) are not refused, because superusers are trusted (section 1). The owner is read from the catalog in the bind query, so no Python resolution is added (Binding
  model freeze). E5 shows why this is needed: `evil` redefined `ev.f`, and the maintenance ran it as `reg`
  (`loot|reg`).
- RLS on a source. Accepted when R bypasses it: R owns the table without `FORCE`, or R has `BYPASSRLS` (E4d, E4e).
  Refused otherwise with today's remedy, plus "grant BYPASSRLS to R" or "register as the table owner". This replaces
  the blanket refusal of PR 446 for those cases.

**Privileges.**

| Role | Needs | Must not need |
|---|---|---|
| R | USAGE on source schemas; SELECT on the columns read; TRIGGER on sources (or ownership); CREATE on the matview schema; TEMP or CREATE on the first schema of the path (binding, TODO.md line 111); BYPASSRLS or ownership for RLS sources | superuser |
| W | INSERT/UPDATE/DELETE/TRUNCATE on base tables (plus SELECT for `WHERE`) | USAGE on the matview schema, EXECUTE, any grant on `__matview_*` |
| D | USAGE on the matview schema, SELECT on the MV | anything on the base tables |

**Drift** (extends `_views_trigger_drift` and `check_schema_drift`). These are catalog facts compared with values
recorded at registration. There is no parsing: `proconfig` is compared as a text array, equal to the recorded one.
- `triggers_modified`: `prosecdef` is false, `proconfig` differs from the recorded value (path, `row_security`),
  `proowner` is not R, or EXECUTE is granted to PUBLIC or to a role other than R (`aclexplode(proacl)`).
- `privileges_drifted` (new): R lost a privilege that registration checked (`has_table_privilege`,
  `has_column_privilege`), or a role other than R holds INSERT/UPDATE/DELETE on a `__matview_*` table.
- `invalid` (existing): a called function's owner is no longer R, or RLS appeared on a source R does not
  bypass. Writes already fail closed through the pinned `row_security = off`.
- `REASSIGN OWNED BY R TO X` changes `proowner` (E9). A change of owner is reported, never followed silently.
- `privileges_drifted` also lists new members of R and new CREATE grants on the matview schema (1.3).

### 2.2 MySQL 8.4, 9.7, 26.x and MariaDB 10.11-13.x

**Status quo (measured, the same on every version).** `CREATE TRIGGER` without a `DEFINER` clause records
`DEFINER = CURRENT_USER` (`reg@%`). Triggers run with the definer's privileges, so W with DML on `t` alone maintains
the MV and cannot read it (M1). The trigger freezes `sql_mode`, `character_set_client` and `collation_connection`
from the creating session. `time_zone`, `div_precision_increment` and `group_concat_max_len` are the writer's (M1
log: `+05:00`, `12`, `7`). That breaks the decided "session settings frozen at registration" policy (M4 decision
6.4) for maintenance.

**Generated objects.**
- **Settings pin.** Every trigger body saves and pins the settings that can change a result (`time_zone`,
  `div_precision_increment`, `group_concat_max_len`, plus the list in `binding/_mysql.py`), then restores them.
  Verified on MySQL 8.4: the trigger saw `+00:00`/`4`, and W kept `+05:00`/`12` afterwards. The restore must also run
  on the error path, through `DECLARE EXIT HANDLER FOR SQLEXCEPTION` that restores and then `RESIGNAL`s. Otherwise a
  failed write leaves W's session changed. The cost is per row (two `SET`s): measure it in slice M2.
- **Bypass.** Today the bypass condition is `COALESCE(@__matview_skip_triggers,0) <> 0 AND
  IS_USED_LOCK('__matview_bypass:<id>') <=> CONNECTION_ID()`. W can meet it without any matview privilege (M2: MV
  `(1,99,4)`, live `(1,555,5)`). Keep the user variable as a prefilter, so the normal path pays nothing extra. When it
  is set, also require a row for `(CONNECTION_ID(), @@server_uuid)` in an R-owned table that only `SQL SECURITY
  DEFINER` procedures `__matview_bulk_begin/_end` write. `_end` refreshes the affected views as R. Only R
  may run them: EXECUTE is granted to no one else, so `bulk_changes()` runs on R's connection (decision 5.5).
- **Temporary tables.** Keep the existing guard. It is still needed, because the definer does not change which
  table a name resolves to (M3: W's temporary `mv_store` received the row when no guard ran). MariaDB before 11.2
  stays unprotected, and the warning stays.

**Registration checks** (refusal plus remedy, tested):
- Binary logging on, `log_bin_trust_function_creators = 0` and R without SUPER: `CREATE TRIGGER` fails with 1419 on
  MySQL 8.4, 9.7 and 26.10 (default config) and on MariaDB 11.8 with `--log-bin`. Detect it before any DDL and refuse
  with both remedies, which GUIDE.md documents (decision 5.4). The variable is deprecated on MySQL (warning 1287).
- matview never writes a DEFINER clause (decision 5.2). A DEFINER other than `CURRENT_USER` would need
  `SET_ANY_DEFINER` (MySQL 8.2+) or `SET USER` (MariaDB; 10.11 also accepts SUPER) (M4: 1227).
- R needs TRIGGER on each source **at fire time**, not only at creation (M4: a definer without it makes every write
  fail with `TRIGGER command denied to user 'svc'@'%'`). It also needs SELECT on sources and DML on `__matview_*`.
- A routine the view calls (MySQL `VIEW_ROUTINE_USAGE`; MariaDB the canonical text, as the binder does today) whose
  `DEFINER` is not R is refused, **whatever its security type**, matching the PostgreSQL rule. An INVOKER routine runs
  as R (M6: `loot` recorded `reg@%`). A DEFINER routine is no safer: O can drop it after registration and recreate it
  as INVOKER, and the next write runs O's code as R before drift runs (rv457, MySQL 8.4 and MariaDB 11.8:
  `reg@%|3|NEW-D`).

**Privileges.**

| Account | Needs | Must not need |
|---|---|---|
| R | SELECT, TRIGGER on sources; CREATE, DROP, ALTER, INDEX, INSERT/UPDATE/DELETE, CREATE VIEW, CREATE ROUTINE, EXECUTE on the database; SUPER or trust when binlog is on | SET_ANY_DEFINER, SUPER otherwise |
| W | DML on base tables | anything on `__matview_*`, CREATE TEMPORARY TABLES (MariaDB < 11.2) |
| D | SELECT on the MV or reader view | anything on base tables |

**Drift.** Neither `DROP USER` nor `RENAME USER` of a definer was refused on any version tested. Afterwards every
write fails (1449; MariaDB 13.1: 1446), and `information_schema.TRIGGERS.DEFINER` still names the old account (M7).
Detection needs no access to `mysql.*`: registration creates `__matview_probe_<view>()` with the same DEFINER, which
reads `LIMIT 0` from each source and each matview table. Drift calls it. A 1449/1446 error is reported as
`definer_invalid`, and a 1142 error as `privileges_drifted`. The probe cannot exercise TRIGGER or DML privileges, so
drift running as R also reads them from `information_schema.TABLE_PRIVILEGES`/`SCHEMA_PRIVILEGES`; run as another
account, it reports them as not verified. In the same pass, `TRIGGERS.DEFINER`, `SQL_MODE`,
`CHARACTER_SET_CLIENT` and `COLLATION_CONNECTION` are compared with the recorded values (`triggers_modified`), and
so are each called routine's `ROUTINES.DEFINER`, `SECURITY_TYPE` and `CREATED` (`invalid`). Residual: an account with
CREATE ROUTINE and ALTER ROUTINE on the database can still swap a routine and have writes run it before drift
notices. GUIDE.md lists such accounts as trusted as R (1.3).
**Replication:** with ROW binlog (the default on MySQL and MariaDB 13.1; MariaDB 10.11-11.8 default to MIXED) replicas
apply row images and do not fire triggers. With STATEMENT or MIXED, unsafe statements fall back to row format. The definer
must exist on a replica only for statement-based events. This is documented, not tested here.

### 2.3 SQLite

No users, grants or definers. Triggers run in the writer's connection, with its authorizer, its temporary schema
and its pragmas. matview binds trigger objects to the trigger's database, so `TEMP` tables do not replace them
(GUIDE.md). Nothing to build. GUIDE.md states that an authorizer that hides columns the triggers read breaks
exactness.

## 3. Behaviour visible to users

- **Registration text and JSON** gain one line or field: `maintenance runs as <R>` (`"maintenance_definer"`). Under
  the diagnostics principle it is never silent. Refusals use the existing refusal format (reason plus remedy). New
  codes come from the shared registry: `FOREIGN_FUNCTION_OWNER`, `SUPERUSER_DEFINER`, `MYSQL_BINLOG_TRUST`,
  `DEFINER_LACKS_PRIVILEGE`. `ROW_LEVEL_SECURITY` now fires only when R does not bypass.
- **Fallback and relaxed lead phrases** do not change: definer rights is not a strategy and adds no relaxed mode.
- **`--check-drift`** gains `privileges_drifted` and `definer_invalid` in text and JSON, each with the statement that
  repairs it. `--repair` re-runs the registration checks and recreates the objects as the connecting role.
- **CLI flags:** none. The definer is the connecting role (decision 5.2). `SUPERUSER_DEFINER` is lifted per
  registration with `--accept-limitation SUPERUSER_DEFINER`.
- **GUIDE.md:** a new section, "Privileges", with the three tables above, replacing the writer-grant prerequisites.
  "Name resolution in maintenance code" gains the pg_catalog-only path, the `row_security` pin and the bypass change.
  The behaviour-under-writes table changes its `mysql_session_skip_flag` row. Every statement is executed by
  `test_readme_examples.py`.
- **Users who granted writers access to `__matview_*`** see those grants reported by drift. The project is
  unreleased, so there is no migration.

## 4. Sequencing, slices, tests

### 4.1 Recommendation

M4 does not rewrite the generators: S4 changes their input (`spec_from_bound`), not the templates or function
headers. But PostgreSQL `SECURITY DEFINER` must not ship before the pg_catalog-only path (2.1). Under today's path it
would turn the function hijack of rv457 from W's rights into R's. The pg_catalog-only path needs every user
expression engine-qualified, and that is exactly S4's canonical text. Qualifying it any earlier means feeding the
canonical text to today's front end, which the M4 measurement shows loses 12% of views and needs S3 first. Hand
resolution in Python is ruled out by the Binding model freeze. So `SECURITY DEFINER` lands with or after S4.

The master hijack itself is fixed separately, outside this design. MySQL trigger-body changes (settings pin, bypass)
touch the `mysql_row_trigger` wrapper and the bodies S5 regenerates, so they go after S5. Waiting for S6 buys
nothing.

**Now** (independent of M4):
1. GUIDE.md privilege model and a native characterization test.
2. PG lifecycle checks: superuser refusal, R's privileges, foreign function owners (already an O-to-W escalation
   today), R's members and broad grants, REVOKE EXECUTE.
3. `pg_catalog.`-qualified matview-own calls and qualified own tables.
4. MySQL/MariaDB probe, routine-definer refusal and binlog-trust refusal.

**After S4:** the PG path pin plus `SECURITY DEFINER` and `row_security = off`, then RLS acceptance and the
per-transaction state. **After S5:** the MySQL settings pin and bypass.

### 4.2 Slices

Each slice is one PR with an Opus review at effort high (security and concurrency), native CI on every server job
it affects, and rollback by revert (the project is unreleased; no switch is kept).

| Slice | Content | Gate | Size |
|---|---|---|---|
| **P0** | GUIDE.md "Privileges" for today's behaviour, plus `test_privileges_native.py`: distinct LOGIN roles, today's writer grants pinned. Fixture `writer_role` for the oracle suites | docs test, PG15/18 jobs | +250 test, +80 docs |
| **P1a** (now) | PG: REVOKE EXECUTE, superuser refusal, R-privilege refusals, foreign-owner refusal, members and broad-grant report, `pg_catalog.`-qualified own calls and qualified own tables, drift (`proowner`, `proacl`, `privileges_drifted`) | refusal tests; drift negatives of 4.3 | +250 / -20 |
| **P1b** (with or after S4) | PG: `search_path = pg_catalog, pg_temp`, user expressions from the engine-qualified canonical text, `SECURITY DEFINER`, `row_security = off`, drift on `prosecdef` and exact `proconfig`. Remove the writer grants from docs and tests | negative tests 4.3 (function hijack included); full native oracle corpus with writes by `writer_role`; mutation targets killed | +200 / -60 |
| **P2** | PG: accept RLS sources that R bypasses (owner without FORCE, BYPASSRLS); a policy added later fails closed; replaces part of PR 446 | oracle over RLS tables with W filtered by policy; `ENABLE RLS` after registration makes the write fail | +120 / -40 |
| **P3** | PG: per-transaction state out of the W-settable GUC (option b; a only with fail-closed missing state) | tamper test: W sets `matview.s3_*`, and runs `DISCARD TEMP` mid-bracket; the MV stays exact or the write fails | +200 / -80 |
| **M1** | MySQL/MariaDB: definer probe, `definer_invalid`/`privileges_drifted`, binlog-trust and definer-privilege refusals, refusal of routines not defined by R, routine drift (`DEFINER`, `SECURITY_TYPE`, `CREATED`) | 8.4, 9.7, 10.11, 11.8, 12.3 | +250 |
| **M2** (after S5) | Settings pin with error-safe restore; bypass requires an R-owned row; R-only `bulk_begin/_end` procedures | W with hostile `time_zone`/`div_precision_increment`, failing write restores; M2 repro exact | +250 / -60 |

### 4.3 Native test plan

- **Roles:** independent connections per role (R, W, D, O, superuser), never `SET ROLE` on one connection, as the
  concurrency standard requires. The oracle is the live view read by R on the same state, after population and after
  INSERT, UPDATE, DELETE, UPSERT, TRUNCATE, rollback and concurrent writers from two W connections.
- **Positive:** W without any grant on `__matview_*`, without USAGE on the matview schema and without EXECUTE still
  maintains every strategy in the corpus. Parametrize the existing native oracle and fuzz suites by `writer_role`
  (one extra connection per test, no extra cases). This gives differential coverage across every view shape at no
  extra runtime.
- **Negative, each must fail closed or stay exact:**
  - W's temporary table named like an MV table or a source, with and without `GRANT ... TO R` (E3a' is the redirect
    that `pg_temp` last prevents).
  - W's `SET search_path`, `SET row_security`, `set_config('matview.s3_*')`, `DISCARD TEMP` inside a bracket.
  - W (as database owner) or O (after `GRANT CREATE ON SCHEMA public TO PUBLIC`) creates `public.lower(varchar)` or
    an operator with an exact-match signature: the MV stays exact and the code never runs as R (rv457).
  - MySQL W takes the bypass lock and sets the variable.
  - W sets `time_zone`, `div_precision_increment`, `group_concat_max_len`.
  - O redefines a function the view calls after registration, or recreates a MySQL DEFINER routine as INVOKER: drift
    reports it, and the write fails or stays exact.
  - A new member of R, and `GRANT ALL ON db.*` to W: reported by drift.
  - RLS enabled after registration.
  - `REVOKE` of R's privileges.
  - `REASSIGN OWNED`, `ALTER FUNCTION ... SECURITY INVOKER`, `GRANT EXECUTE ... TO PUBLIC`.
  - MySQL `DROP USER` and `RENAME USER` of R.
- **Refusal tests** assert the lead phrase, the reason and the remedy, then register the remedy and compare it with
  the live view (PR quality bar).
- **Mutation targets** (added to `mutation_testing.py`): drop `SECURITY DEFINER`; drop `row_security = off`; move
  `pg_temp` first; a path that is not pg_catalog-only; one unqualified user function; skip REVOKE; skip the owner
  check; accept MySQL DEFINER routines of other accounts; drift ignoring `proowner`/`proacl`; MySQL bypass without the
  R-owned row check; settings pin without restore on error. Each must be killed by a test above.
- **Matrix:** PG 15 and 18 (19 when CI has it), MySQL 8.4 and 9.7, MariaDB 10.11, 11.8 and 12.3. One container at a
  time with a memory limit.

### 4.4 Performance (PG 18.7, measured; shared VM, interleaved rounds)

Function call, plpgsql `RETURN 1`, 30 rounds of 50k calls, median per call:
- invoker, no `SET`: 0.38 us
- invoker with `SET search_path` (today): 0.59 us
- plus `SECURITY DEFINER`: **0.59 us**
- plus `SET row_security = off`: 0.73 us

`SECURITY DEFINER` adds nothing measurable, because a function with any `SET` already runs through
`fmgr_security_definer`. Each pinned setting adds about 0.14 us per call.

Statement trigger (transition table, `INSERT ... ON CONFLICT` into a 100-group aggregate), 40 rounds of 1,000
single-row INSERTs, median per statement: 210, 258, 234 and 235 us for the four variants. That spread is VM noise,
with no ordering. The trigger cost (about 200 us) dominates, and the 0.14 us setting cost is under 0.1%.
There is no inlining loss: the maintenance functions are plpgsql and already carry `SET`, so the planner never
inlined them. MySQL/MariaDB: no change to the trigger rights. The per-row settings pin is unmeasured, and M2 must
measure it on a bulk INSERT of 100k rows and report it against the tier-1 budget.

### 4.5 Rollback

Revert the slice. Objects created by a reverted slice are recreated by `--repair` as the current code generates
them. The definer attributes are visible in drift, so a partial state is reported, not silent.

## 5. Owner decisions (2026-12-15)

1. **Superuser registrar: refused by default** (`SUPERUSER_DEFINER`; opt-in with `--accept-limitation
   SUPERUSER_DEFINER`). The MySQL/MariaDB equivalent is an account holding SUPER.
2. **No `--definer` flag.** The definer is the connecting role or account. A PG login that registers after `SET ROLE`
   is a member of R, and drift reports it (1.3).
3. **Functions, operators and routines owned by other roles are refused**, with the remedy "re-own to R or inline
   the expression". MySQL/MariaDB applies this whatever the security type. Superuser-owned objects (built-ins,
   extension members) count as trusted (section 1).
4. **Binlog:** both remedies (SUPER, or `log_bin_trust_function_creators = 1`) are documented and named by the
   `MYSQL_BINLOG_TRUST` refusal.
5. **Bulk bypass is registrar-only:** `__matview_bulk_begin/_end` are executable by R alone.
6. **Error-DETAIL leak to writers** (E6): accepted as a documented residual.

## Appendix: experiments

Native, on hand-written SQL that reproduces matview's generated shapes (statement-level `SECURITY DEFINER`
transition triggers on PostgreSQL; the exact `mysql_row_trigger` bypass guard on MySQL). This is not matview itself.
Each role is a distinct LOGIN using an independent connection. One container at a time, 1 GiB limit.

- **PG 15.20, 18.7, 19.0** (identical results):
  - **E1:** a definer trigger maintains for W, which has no EXECUTE and no USAGE on `mv`.
  - **E1b:** an invoker trigger fails for W.
  - **E2:** CREATE TRIGGER needs TRIGGER on the source.
  - **E3:** a path without `pg_temp` resolves to W's temporary table. **E3a':** if W grants that table to R,
    maintenance is silently redirected (MV `(1,99,4)`, live `(1,500,5)`).
  - **E3b/E3c:** with `pg_temp` last there is no redirect, even after W's `SET search_path = pg_temp, public`.
  - **E4:** with RLS, a non-bypassing R silently emptied the MV.
  - **E4b/E4c:** `row_security = off` raises instead, also when W sets `row_security = on`.
  - **E4d:** BYPASSRLS is exact.
  - **E4e:** owner with FORCE raises.
  - **E5:** escalation through a function owned by O.
  - **E6:** DETAIL leak.
  - **E7:** W's GUC is visible in definer code. A definer-created temporary table cannot be read, written or dropped
    by W, but W can pre-create one (owner `w`).
  - **E8:** W cannot set `session_replication_role`.
  - **E9:** `DROP ROLE` of R fails; `REASSIGN OWNED` moves `proowner`.
- **MySQL 8.4.13, 9.7.4, 26.10.0; MariaDB 10.11.19, 11.8.9, 13.1.2** (identical except error numbers and the default
  binlog):
  - **M0:** 1419 for non-SUPER CREATE TRIGGER with binlog on.
  - **M1:** status quo DEFINER; frozen and unfrozen settings.
  - **M2:** bypass by W.
  - **M3:** temporary table redirect without the guard.
  - **M4:** naming another definer needs SET_ANY_DEFINER or SET USER; the definer needs TRIGGER at fire time.
  - **M5:** the definer probe works.
  - **M6:** an INVOKER routine owned by O runs as R.
  - **M7:** DROP or RENAME of a definer succeeds, and every write then fails.
- Not run: PG 16/17, MySQL replication, MariaDB 12.3, the MySQL per-row settings-pin cost.
- **Independent review (rv457; PG 18.7, MySQL 8.4.13, MariaDB 11.8.9)** reproduced 9 of the experiments above and
  added three:
  - a `public.lower(varchar)` hijack under the pinned path (MV `pwned|2`, live `hello|2`; as definer, loot `reg|2`);
  - a MySQL/MariaDB DEFINER routine recreated as INVOKER after registration (`reg@%|3|NEW-D`);
  - `DISCARD TEMP` removing R's temporary state table mid-transaction.
