# SQL quality audit coverage ledger

Rolling ledger. Update only with evidence from an identified commit and execution. A CI success does not automatically cover every named workload in a corpus.

## 2026-12-28 — master e14cca4b46a6974e8aae9145a7fa3611ecb4c4e9

- Required CI: [run #51717246040](https://github.com/CAFxX/matview/actions/runs/51717246040), success; SQLite standard and alternative drivers, PostgreSQL 15/18/19, MySQL 8.4/9.7, MariaDB 10.11/11.8/12.3 workflow rows.
- Extended fuzz: [run #52156941441](https://github.com/CAFxX/matview/actions/runs/52156941441), success; SQLite 3.46.1, PostgreSQL 18.7, MySQL 8.4.13, MariaDB 12.3.4; scale 2, 3 scenarios/seed, 70 views/schema, 60 mutations/scenario, four fixed plus four random seeds per engine.
- Mutation sensitivity: 593/593 curated mutants killed on Python 3.11 and 3.15 SQLite jobs in required CI.
- Native per-manifest exact differential coverage: not established by these aggregate campaigns; retain planned/unmapped status for named manifest cases.
- Current-master generated SQL/EXPLAIN capture: not performed.
- DBA alternative benchmark this run: not performed.
- No new confirmed defect or minimized regression proposal.
- Skill source: fetched from closed PR #494 branch only; absent on master. PR #494 maintainer review declined restoring its audit scaffolding and all-engine CI wiring.
