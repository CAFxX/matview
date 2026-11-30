# SQL quality audit

This directory is the durable workload, coverage, and review workspace for
`.agents/skills/matview-sql-quality-auditor/SKILL.md`.

The question is stricter than "does it work?": **would a senior DBA write
materially less work for this exact view, engine, and version without changing
SQL semantics?**

## Contents

- `corpus/marketplace.sql`: realistic shared schema and adversarial seed data.
- `corpus/manifest.json`: named view workloads, feature/interactions,
  dialect applicability, and mutation profiles. Planned is not tested.
- `coverage.json`: update only after actual execution.
- `reports/YYYY-MM-DD.md`: immutable dated reports.
- `findings/README.md`: required finding format.

## Existing test infrastructure

Extend, do not fork, Suite 12/13 and `DifferentialSQLFuzzer` in
`test_matview_sync.py`, schema-aware SELECT AST generation in
`test_query_ast_fuzzer.py`, `test_p1_hypothesis_stateful.py`, exact-oracle
adversarial/mutation-sensitivity tests, and native engine suites.

The current fuzzer is explicitly limited by template-driven scenarios/DML and
largely fixed schema topology. The seed catalog makes gaps visible; the skill
must expand schema-aware generation and measure structural coverage.

## Evidence levels

1. Parsed.
2. Compiled/generated offline.
3. Native executed.
4. Differentially verified against the original SELECT after every transition.
5. Measured (repeatable benchmark or actual plan).
6. Independently adversarially reviewed against a DBA alternative.

Never collapse these into "tested". A SQL parser accepting a query is not
evidence of planner support or correct native maintenance.

## Corpus sanity tests

`tests/audit/test_corpus.py` validates manifest integrity, executes every workload declared for SQLite against the shared fixture using native SQLite, and specifically asserts that the `NOT IN` seed contains a NULL-producing subquery. These checks validate seed executability only; they do not claim matview compilation, incremental maintenance, or exact-oracle coverage.

## Entry points

Read `AGENTS.md` and the skill first. Existing focused entry points include:

```sh
python3 -m pytest -q test_query_ast_fuzzer.py test_p1_hypothesis_stateful.py
python3 -m pytest -q test_oracle_adversarial_boundaries.py test_oracle_mutation_sensitivity.py
python3 test_matview_sync.py --fuzz
```

Check prerequisites and CI matrix; these are not substitutes for native
PostgreSQL, MySQL, MariaDB, and SQLite execution. Preserve replay parameters
with `scripts/fuzz_failure_report.py`. Split dialect-specific cases rather
than assuming cross-dialect equivalence.

## Governance

Audit-only runs may update corpus, coverage, reports, and TODOs, but not
production generator code. Confirmed bugs require minimized permanent
regressions. Material inefficiencies require an equivalent DBA alternative and
evidence. Coverage gaps are not defects until reproduced. Never fabricate
benchmark results or overwrite dated reports.
