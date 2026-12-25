# Contributing

How matview is tested and how to validate a change locally. User
documentation is in the [README](README.md) and the [user guide](GUIDE.md);
where each kind of documentation lives is in [Documentation rules](#documentation-rules).

Read [AGENTS.md](AGENTS.md) first: tests are designed from the documented
contract, native runs are distinguished from transpiled ones, every claim in
documentation must be backed by an exercised test, and the Git/PR workflow is
specified there. [TODO.md](TODO.md) is the prioritized backlog of open work; completed
work is in [TODO-DONE.md](TODO-DONE.md).

## Running tests

Most `test_*.py` modules are standalone scripts (`python3 test_x.py`). The
Hypothesis stateful, native bulk-statement, native DML-interaction, PostgreSQL
statement-maintenance and PostgreSQL logical-subscription modules run under
`pytest` and are invoked that way by the Makefile regression target. Every root
`test_*.py` module must be listed in the Makefile (`test` or `REGRESSION_TESTS`);
`test_readme_examples.py` enforces it. The authoritative list of what runs in
which job is the step list in [`.github/workflows/ci.yml`](.github/workflows/ci.yml).
Commonly used entry points:

```sh no-run
python3 test_matview_sync.py              # main suite: unit, integration, differential fuzzing
python3 test_matview_sync.py --fuzz       # only the differential fuzzer and regression corpus
python3 test_matview_sync.py --fuzz --fuzz-scale 3
python3 test_matview_sync.py --suites 2-8 # a subset of the suites (CI shards the main suite this way)
python3 test_matview_sync.py --suites 12 --seed-shard 0/2   # half of Suite 12's fuzz seeds
# replay a logged seed: copy the command printed with it ("[FUZZ SEED] ... reproduce with:"),
# which pins the campaign sizes too; a seed alone replays different scenarios
MATVIEW_FUZZ_SCALE=2 MATVIEW_FUZZ_SCENARIOS=3 MATVIEW_FUZZ_VIEWS_PER_SCHEMA=70 MATVIEW_FUZZ_MUTATIONS=60 MATVIEW_FUZZ_SEEDS=20261106 python3 test_matview_sync.py --fuzz
python3 test_concurrent_backfill.py       # independent-session backfill concurrency
python3 test_query_ast_materialization.py # generated SELECT ASTs materialized and compared
python3 mutation_testing.py --list        # curated mutants; run without --list to check they are killed
python3 test_readme_examples.py           # executable documentation, links, CI matrix
pyright                                   # static type check (pip install -r requirements-dev.txt)
make test                                 # core SQLite suites + standalone regressions + strength reporting
make test-regressions                     # only the standalone regressions + strength reporting
```

Native engines are enabled by environment variables; without them those tests
are skipped and only SQLite (plus transpiled) paths run:

```sh no-run
POSTGRES_DSN="postgresql://postgres:password@127.0.0.1:5432/matview_test" python3 test_matview_sync.py
MYSQL_DSN="mysql://root:password@127.0.0.1:3306/matview_test" python3 test_matview_sync.py
SQLITE_COMPAT_ENGINE=apsw python3 test_matview_sync.py   # apsw, sqlcipher, libsql, sqlite3mc, sqlean
```

`make test` runs `test_matview_sync.py`, `test_concurrent_backfill.py`,
`test_query_ast_fuzzer.py`, `test_query_ast_materialization.py` and
`test_docker_test_env.py`, then `make test-regressions`: the standalone
regression programs listed in the Makefile and `test_strength_reporting.py`.
Native-engine portions of these programs are skipped unless their DSNs are
configured. These targets are not a claim of full CI equivalence.

`make docker-test` starts the PR gate's PostgreSQL 15/18, MySQL 8.4/9.7 and
MariaDB 10.11/11.8/12.3 server images with Docker Compose
([`docker-compose.yml`](docker-compose.yml); the test runner image is the
[`Dockerfile`](Dockerfile)), then runs [`run_docker_tests.py`](run_docker_tests.py)
in the `test-runner` service and tears everything down. The runner executes
`test_query_ast_fuzzer.py`, `test_query_ast_materialization.py`,
`test_matview_sync.py` and `test_concurrent_backfill.py` on SQLite, and for
each server checks its product and version with `verify_engine_matrix.py`, then
runs `test_matview_sync.py` and `test_concurrent_backfill.py` against it.
`run_docker_tests.py --engine <id>` selects one engine (`postgres15`,
`postgres18`, `postgres19`, `mysql84`, `mysql97`, `mariadb1011`, `mariadb118`, `mariadb123`,
`sqlite` or `all`), `--skip-sqlite` skips the SQLite part and `--host` connects
through the host-mapped ports instead of the container hostnames.
`make docker-up` and `make docker-down` start and remove the database
containers and their volumes without running tests. These targets run a subset
of the PR gate; `make presubmit-full` below is the local runner for the full
gate.

## Local presubmit

`scripts/presubmit.py` derives its plan from `.github/workflows/ci.yml` and runs
the PR-gate jobs locally with the same `run:` steps and `env:` (needs PyYAML:
`pip install -r requirements-dev.txt`):

```sh no-run
make presubmit        # fast: path classification + affected SQLite-job steps on the working tree
make presubmit-full   # every PR-gate job/matrix row of HEAD, in parallel; logs under .git/presubmit/runs/
make install-hooks    # pre-push refuses commits whose tree lacks a full-tier stamp
```

`make presubmit-check` exits 0 only if a valid full-tier stamp covers HEAD, and
`make test-presubmit` runs the presubmit script's own self-test
(`scripts/test_presubmit.py`, also a CI step). Exit codes: 0 green, 1 failed, 2 plan error, 3 incomplete. Rows whose Python
(`python3.N` or `PRESUBMIT_PYTHON_3_N`) or container runtime
(`PRESUBMIT_CONTAINER_RUNTIME`, default `docker` then `podman`) is unavailable
are reported as not verified and never count as green. Only a fully green
full-tier run writes a stamp (`.git/presubmit/stamps/<tree>.json`). A local
green run is not proof of a green GitHub run; `--help` and the stamp's
`not_covered` list state what differs.

## Lint

`make lint` runs `ruff check .` with the bug-class rule set in `.ruff.toml`
(undefined names, redefinitions, unused locals, syntax errors; style rules are
off on purpose). It covers the root `test_*.py` files, which `pyright` does not
(`pyrightconfig.json`), and has no known findings or per-file ignores. The `lint`
job of `.github/workflows/ci.yml` runs it together with actionlint, yamllint
(`.yamllint.yml`) and gitleaks (`.gitleaks.toml`), all pinned, in about 3 s
and in parallel with the matrix; it is not a required check yet (`TODO.md`,
"Make the `lint` CI job required").

## Alternatives evaluated (2026-12)

- `nektos/act` (v0.2.99, `catthehacker/ubuntu:act-24.04`, host network, Lima
  rootless docker) was run on the real `ci.yml` for SQLite 3.11, PostgreSQL 18
  and MySQL 8.4, and not adopted. The database jobs run end to end (the
  `docker run -p` steps, `127.0.0.1` DSNs, `if: failure()` log dump and
  `ci_parallel.py` all work) but: the test steps took about 35 min each
  (CI: 11 to 17 min; the three ran concurrently on a shared VM, so this is a
  load figure, not a pure act overhead); the SQLite job hit `parser stack
  overflow` in three mutation baselines because the act image has SQLite
  3.45.1 and the GitHub runner 3.46.1 (a fidelity gap that presubmit, which
  uses the local interpreter, does not share); `actions/upload-artifact` needs
  an `ACTIONS_RUNTIME_TOKEN`, so every run ends red and the `if: always()`
  step failure skips all later steps; the fixed `--name postgres-srv` /
  `-p 5432:5432` / `-p 3306:3306` steps cannot be remapped (no two database
  jobs at once, and a clash with any other container on the shared daemon),
  and act leaves those containers and its job containers behind; `-j` still
  runs `classify`; the rootless VM daemon needs `--container-daemon-socket
  /run/user/1000/docker.sock` on the command line (a project `.actrc` may not
  set it in 0.2.99); and act has no fast tier, affected-test selection,
  documentation-only classification or attestation stamp, all of which
  `scripts/presubmit.py` provides. Replacing the port/name remapping needs
  workflow rewriting, which is exactly `presubmit.py`'s `ContainerPlan`.
- MegaLinter (v10.2.0, python flavour) was measured and not adopted: a
  6.6 GB image for about 11 s of linting. The same useful checks (curated ruff
  rules, actionlint, yamllint, gitleaks) run in about 3 s as plain tools; see
  `TODO.md` for the CI plan.

## How the tests establish correctness

- Differential oracle: after installing a view and after each mutation, the
  tests run the original `SELECT` natively against the same database state and
  compare it with the materialized view: row multisets, values and NULLs, and
  the native result metadata. The oracle does not use the compiler's output.
  The contract is exact equality with no tolerances (AGENTS.md): the
  comparator has no error budget, and only the best-effort columns of a view
  installed under an explicit float opt-in skip a float's value
  (`ValueNotCompared`). Open oracle gaps are in
  [Complete the Differential Oracle's Semantic and Fault-Detection Contract](TODO.md).
- Generators: `SchemaCoverageTracker` records the schema topologies, constraint
  kinds and column type families that the scenario generator produced; a
  recursive DML AST generator produces the mutations;
  `SchemaAwareSelectFuzzer` (`test_query_ast_fuzzer.py`) produces recursive
  SELECT AST queries. Large parts of scenario and query generation are still
  template-based; see
  [Replace Fixed-Structure Scenario Generation with Genuine Schema Generation](TODO.md).
  `test_strength_reporting.py` reports structural coverage separately from
  workload statistics (views registered, assertions executed), which measure
  volume, not coverage.
- Native vs transpiled: only runs against a real engine count as evidence of
  that engine's semantics; `TranspiledConnectionAdapter` runs are auxiliary.
- Concurrency tests use independent connections with explicit synchronization.
- Mutation testing: `mutation_testing.py` applies curated source mutants and
  requires the targeted regression tests to fail (`python3 mutation_testing.py
  NAME ...` runs selected mutants); it runs in the `sqlite-mutation` PR-gate
  jobs. `test_oracle_mutation_sensitivity.py` (in the `sqlite` jobs) checks
  that the differential oracle itself detects injected faults.
- Static typing: `pyright` (version pinned in `requirements-dev.txt`, settings in
  `pyrightconfig.json`, `standard` mode, 0 errors) runs once in the oldest-Python
  SQLite cell of the PR gate and fails the required check;
  `test_p1_static_typing_gate.py` checks the gate configuration and the mixin
  contract. Write suppressions as `# pyright: ignore[rule]  # reason`.

## CI organization

- PR gate ([`.github/workflows/ci.yml`](.github/workflows/ci.yml); runs on pull
  requests, pushes to the trunk, `merge_group` and on demand): the jobs in
  the [CI matrix](GUIDE.md#ci-matrix), aggregated into the required `CI success` check.
  The jobs are `sqlite` (CPython 3.11 and 3.15; also runs the oracle
  mutation-sensitivity, executable-documentation, presubmit self-test and
  pyright steps), `sqlite-mutation` (the curated mutants on the same two
  CPythons), `sqlite-compat` (APSW, SQLCipher and libSQL on Python 3.12, one pool each, in one job;
  at most 19 gate jobs run per workflow run: the repository's concurrent-job cap is 20),
  `postgres` (15, 18, each split into a `suites` and a `modules` cell),
  `mysql` (8.4 in a `suites` and a `modules` cell, 9.7 in one) and `mysql-compat` (MariaDB 10.11,
  11.8, 12.3), preceded by a `classify` job. `CI success` always runs, requires
  `classify` plus either `docs-only`, every matrix job, or (push to master only)
  evidence of a verified tree (below) to have succeeded, and
  is the only required check; a `BLOCKED` merge state while it is pending is not
  a failure. A pull request that changes only whitelisted documentation files
  (for example `TODO.md`, `TODO-DONE.md`, `AGENTS.md`, `CONTRIBUTING.md`, anything under
  `docs/`) skips the matrix, so on such a pull request the executable examples
  of `CONTRIBUTING.md` and `docs/internal-api.md` are not run
  (open: [Run the Executable Documentation in Docs-Only PRs](TODO.md));
  changes to `README.md` or `GUIDE.md` run the full gate because their examples
  and generated tables are tests.
  The authoritative whitelist is the `classify` job's `documentationPaths`.
  Its fuzz campaign uses fixed seeds only (the workflow-level `MATVIEW_FUZZ_*`
  settings: seeds 20261106 and 1337, scenarios 1-2, 70 views and 60 mutations
  per scenario, no random seeds), so a fuzz failure in the gate reproduces from
  the tested revision. A new push to a pull request cancels that PR's older run.
- Master-push tree lookup ([`scripts/ci_lookup.py`](scripts/ci_lookup.py), a step
  of `classify`, tested by `scripts/test_ci_lookup.py`). A rebase-only merge of an
  up-to-date PR puts the PR's commits on master with new SHAs and the same git
  tree, so the full matrix on that push would repeat what the PR run proved.
  On a push to `master` only, `classify` skips the six gate jobs and `CI
  success` passes on the evidence (PR number, head SHA, check-run URL in its
  output and summary) if ALL of this holds, each proven from the GitHub API and
  git: exactly one merged PR of this repository (no fork, base `master`) has the
  tip as its merge commit; the commits landed since the previous tip are exactly
  the PR's commits, and the PR head contains that previous tip; the tree of the
  PR head equals the tree of the tip (so the workflow files are identical too);
  that head has exactly one check run `CI success` from the GitHub Actions app
  (app id checked, not the name), concluded `success` within 14 days; it is the
  job of a `pull_request` run of `ci.yml` on that head and branch, first attempt
  only (a pass on a re-run is never evidence), whose job list shows the
  documentation-only job skipped and every gate job that the workflow itself
  defines (names derived with `scripts/presubmit.py`) successful; and the commit
  that run really tested (named by its `Tested commit` classify step: the head
  merged into the PR's base at that time) is a commit of that PR against
  `master`, has the head as a parent and has the tree of the tip. The last
  condition closes the retarget attack: a PR opened against another branch is
  green on merge(head, other base), is retargeted to master without a new run
  (`edited` is not a trigger) and would otherwise land a tree nobody tested.
  Anything else, and any API error, timeout, rate limit, malformed answer or
  exception, leaves the matrix to run exactly as before (fail closed). Pull
  requests, `merge_group`, `workflow_dispatch`, schedules and `ci-extended.yml`
  always run in full; nothing a PR runs is reduced. Why this is equivalent:
  strict freshness (a PR merges only when its head contains master) plus
  rebase-only merges keep the PR's tested tree equal to the pushed tree, and the
  lookup checks that equality on the commit the run tested, not on the head;
  trust assumptions:
  branch protection keeps those rules, master only moves forward, and the
  GitHub API and Actions app are honest. The aggregator cannot be satisfied by
  skipped jobs without that evidence on a push (property-tested against the real
  aggregator script).
- In-job parallelism: the `sqlite`, `sqlite-mutation`, `postgres`, `mysql` and
  `mysql-compat` jobs run their work as a pool through
  [`scripts/ci_parallel.py`](scripts/ci_parallel.py): `--jobs N`, `--task CMD`
  for the parallel phase, `--one-at-a-time REGEX` for parallel tasks that must
  not overlap each other (modules that read server-wide lock caches), and
  `--serial CMD` for modules with deliberate timing (negative waits, wall-clock
  or statistics-flush bounds), which run alone afterwards. Each task gets its
  own database on the job's server, its own `TMPDIR` and its own fuzz manifest;
  a task is never retried.
- Scheduling: with `--durations FILE` the pool starts the longest task first,
  by the wall times earlier runs recorded in `FILE` (`ci-durations.json`, kept
  in the Actions cache per job and matrix cell). Unrecorded tasks start first,
  in the order of a hash of their command. The file changes the start order
  only; a missing or unreadable file is ignored.
- Splits that must stay exact, all checked by
  `test_p2_ci_matrix_verification.py`: `test_matview_sync.py` shards
  (`--suites`, Suite 12 with `--seed-shard`) run every suite once; the
  one `mutation_testing.py --jobs N` task runs every mutant once; a pytest module
  split between the phases uses `-k EXPR` and `-k 'not (EXPR)'`; and every gate
  job's set of test programs is pinned (`GATE_JOB_PROGRAMS`; the `sqlite` job
  runs every `test_*.py` except the PostgreSQL-only ones), so dropping a module
  from one job fails even when another job still runs it.
- Live-engine jobs set `MATVIEW_EMULATED_BACKENDS=skip`: the engine-independent
  emulated (transpiled) batches run only in the SQLite jobs.
- Dependencies are installed with a pinned `uv` (`UV_VERSION`); the MySQL and
  MariaDB data directories are tmpfs mounts.
- When adding a test module, add it to the `sqlite` pool and, if it uses a live
  engine, to those jobs' pools and `GATE_JOB_PROGRAMS`; add it to the Makefile.
- M4 census ([`m4_census.py`](m4_census.py), slice S0 of the compile-from-the-bound-form
  restructure): the pool step of the `sqlite` job (Python 3.11
  cell), and of the `postgres` (15 and 18 matrix: version 18), `mysql` (8.4) and
  `mysql-compat` (MariaDB 11.8) jobs, record for every compile the corpus modules
  perform the maintenance strategy, the stored column types, the trigger tables and the
  diagnostic codes (the step sets `MATVIEW_CENSUS_DIR` and puts
  [`scripts/census_site`](scripts/census_site) on `PYTHONPATH`; its `sitecustomize`
  imports the recorder only when the variable is set, so nothing runs otherwise). The
  next step compares them with the golden `fixtures/m4_census/<engine>.json` (one view
  per line, of one engine version; the SQLite golden also holds the offline compiles
  for every dialect). It adds no database work and fails when support is lost: a view
  whose strategy got worse (algebraic delta, group-scoped delta, full refresh,
  refused, crashed), or a per-target count of views at or above a strategy that
  dropped, or a recording error. Improvements, new and vanished views and changed
  types, trigger tables or diagnostics are printed, not failed. A run is compared on
  the (engine target, test program or `test_matview_sync` shard) pairs it exercised.
  To review a change of the golden, regenerate it against a server of the golden's
  version (the CI pool steps of that engine, corpus modules only; a few tens of
  minutes) and read the line diff; `--verify` compares strictly instead, to show that a
  golden reproduces:

  ```sh no-run
  POSTGRES_DSN=postgresql://postgres:password@127.0.0.1:5432/matview_test python3 m4_census.py regenerate postgres --jobs 4
  ```

  `m4_differential(old, new, ...)` in the same module compares two compile paths
  on one native database state (strategy, stored types, trigger tables,
  diagnostics) and runs the live-view oracle on both.
- Extended random-seed fuzz
  ([`.github/workflows/ci-extended.yml`](.github/workflows/ci-extended.yml)):
  every push to master, nightly and on demand; the scale-2 campaign with fresh
  random seeds on SQLite and native PostgreSQL 18, MySQL 8.4 and MariaDB 12.3.
  Not a merge gate. Each job uploads its `fuzz-campaign.json` manifest and a
  failing-seed report with replay commands; a failing push or nightly run
  opens or comments on one issue labelled `ci-extended-fuzz`. Each confirmed
  failure is added to the permanent regression corpus in its fix PR.
- Deferred compatibility sweep
  ([`.github/workflows/ci-deferred.yml`](.github/workflows/ci-deferred.yml)):
  nightly and on demand for additional versions and the minimum declared
  dependency versions (exact pins derived from `requirements.txt`, Python
  3.11); weekly (Sunday) and on demand for the scale-3 fuzz campaigns (one job
  per target and seed shard, one seed each), which upload failing-seed reports
  with replay commands. Not a merge gate; a failing
  scheduled run opens or comments on one issue labelled `ci-deferred`.
- Both non-required workflows report through `scripts/ci_failure_issue.js`.
  Opening issues requires GitHub Issues to be enabled for the repository; while
  they are disabled, the reporting job fails instead, with the full report in
  its job summary, so a failure is never silent.
- Every CI job has a `timeout-minutes` limit: 25 minutes for PR-gate jobs (the
  `mysql-compat` MariaDB jobs have 40), 60 for the deferred sweep jobs, 20 for a
  scale-3 fuzz shard, 120 for the extended fuzz jobs, 5-10 for bookkeeping jobs.
  The standing target is at most 15 minutes per job: shard or parallelize a
  slow job (with isolation) instead of raising its limit.

## Executable documentation

`test_readme_examples.py` runs in the SQLite PR-gate jobs and executes
`README.md`, `GUIDE.md`, `CONTRIBUTING.md` and `docs/internal-api.md`. Fenced
blocks follow this convention:

- Every `python`, `sh`, `bash` or `console` block is marked `run` or `no-run`
  in its info string (for example ```` ```python run ````); an unmarked block
  fails the test. `no-run` blocks are only syntax-checked.
- `python run` blocks run one by one in a fresh interpreter with the checkout
  on `PYTHONPATH`, so they must be self-contained (use in-memory SQLite).
- `sh run` blocks of a document run in order with `bash -euo pipefail` in one
  shared temporary directory, as if from a checkout; that document's
  `sql file=NAME` blocks are written there first.
- A `text output` block right after a `run` block is that block's exact
  expected standard output.

The test also checks internal anchors, relative file links (and their anchors
within these documents), that every link to `TODO.md` or `TODO-DONE.md`
names an existing item of that file by its exact title, and that the CI matrix tables in `GUIDE.md` match the
workflows (`python3 test_readme_examples.py --print-matrix` regenerates them).
The DML and trigger interaction matrix in `GUIDE.md` is generated and checked
by `test_native_dml_interactions.py`.

## Documentation rules

- `README.md` is user-facing only and short: what matview is and how to start.
  `test_readme_examples.py` holds its size cap and the patterns banned from it
  (internals, status or progress prose, PR numbers, dates).
- `GUIDE.md` is the user reference for the command-line interface, the only
  supported user surface: commands, options, supported SQL, guarantees,
  limitations, operations.
- The Python API is internal and is described only in
  [docs/internal-api.md](docs/internal-api.md).
- Internals, testing and CI belong in this file; designs and research belong in
  `docs/` (each with a one-line `Status:` at its top that says what is
  implemented and where the open parts are tracked).
- Open work, known gaps and decisions still to take belong in `TODO.md`, never
  in `README.md` or `GUIDE.md` as "planned" prose.
- Documentation states current behavior. No changelogs, progress notes, PR
  numbers or dates in documents; history is in Git.
- Every example in `README.md` and `GUIDE.md` (and in this file and
  `docs/internal-api.md`) is executed by `test_readme_examples.py`; see
  [Executable documentation](#executable-documentation).

## Review checklist

Every review, own or independent, walks this list (AGENTS.md requires it):

- Design before code for a production fix that changes a maintenance strategy
  or its routing: a short design note (shapes covered, strategy, cost class per
  engine, live-view oracle tests planned) gets the independent Opus adversarial
  review first; the code review then checks the code against the accepted note.
  Evidence: #506 had 9 review rounds, rounds 2-7 design send-backs
  (periodic-reports/process-efficiency-2026-12-25.md, tweak 4).
- Semantic equivalence: every new or changed view shape, DML kind and engine is
  checked against the independent oracle (the original view run natively on the
  same database state), not against generated SQL or backing-table state;
  native engines are exercised, not only transpiled runs.
- No weakened tests: no skipped, loosened, normalized or tolerance-broadened
  assertion; every mismatch found has a minimized, deterministic, permanent
  regression test; important tests have been shown to fail under an injected
  fault (`mutation_testing.py` or a targeted mutant).
- Concurrency claims are tested with independent connections and deliberate
  synchronization.
- Test-duration impact is stated (before and after, for each gate touched) and
  justified; slow tests stay out of the per-change gate.
- Documentation is updated in the right file (see
  [Documentation rules](#documentation-rules)); `README.md` stays user-facing
  and short; new examples are marked `run` or `no-run`.
- A user-facing feature has a CLI surface, is documented in `GUIDE.md`, and has
  CLI-driven tests.
- Fallbacks and relaxed modes are announced with the fixed lead phrases, and
  refusals are explicit (never a silently divergent result).
- Known gaps and exclusions are recorded in `TODO.md` under the item they
  belong to.
- `pyright` is clean (0 errors), and new mixins inherit `MixinHost`.
- Git and PR workflow in AGENTS.md was followed (topic branch, exact-head CI,
  stack and base verified).
- Ephemeral artifacts (worktrees, containers, scratch files, branches) created
  for the change have been removed.
