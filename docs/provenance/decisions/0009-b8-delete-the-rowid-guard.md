# 0009: The subquery guard on the SQLite rowid rewrite is deleted as unreachable code

- Status: accepted (landed in train 5, PR 490; master commits 86903e62, db609ba5)
- Who: B8 fix agent (item 445, queue file `fixqueue.md`), lead's brief; reviewed independently
- When: 2026-12-18
- What: the guard (`subquery_depth` code, 8 lines) around the rowid rewrite in `matview/dialects/base.py` is removed; a test with 9 subquery-rowid views and a spy asserts that no subquery ever reaches the rewriter; the curated mutant `sqlite-implicit-rowid-not-bound-to-the-row-written` was kept (its source text updated, still killed).
- Why: dead code that cannot be exercised is untestable and misleads readers (AGENTS.md "rework or delete before adding").
- Evidence:
  - VERIFIED (author): 19 views produce byte-identical trigger SQL with and without the guard; no expression containing a subquery reached the rewriter in `test_sqlite_implicit_rowid.py` or in the full `test_query_ast_materialization.py` fuzz (1m52s).
  - VERIFIED (independent reviewer, separate method): a spy on `_rewrite_expr_for_record` over 37 subquery-rowid shapes by 4 base tables (INTEGER PRIMARY KEY, TEXT key, no key, WITHOUT ROWID), on SQLite 3.46.1 and 3.54.1, found 93 shapes registered, 44 refused, no subquery ever reaching the rewriter and no MV-vs-live mismatch after population or 12 DML statements. Shapes: JOIN ON, aggregate FILTER, window PARTITION/ORDER, UNION ALL branches, CTEs, derived tables, LIMIT, EXISTS in SELECT/HAVING, a correlated `rowid` against a WITHOUT ROWID table, self-joins, json_each, nested set ops. Reasoning: the same scanner already rewrote non-rowid column names inside subqueries with no guard, so a subquery reaching it would already break ([reviewer journal](../journal/2026-12-18-opus-review-of-b8-test-infra-branch-aad455e9.md)).
- Alternatives rejected: keeping the guard "for safety" (it is unreachable, and an unreachable guard cannot be tested); turning it into an assert (the spy test pins the invariant instead).
- Verification: the reviewer was told to treat the deletion as suspect ("looks dead") and tried to reach it with 37 shapes; it could not.
- Journals: [B8 fix agent](../journal/2026-12-18-fix-batch-b8-test-infra-flaky-guards-a5ed81ff.md), [B8 reviewer](../journal/2026-12-18-opus-review-of-b8-test-infra-branch-aad455e9.md)
- Commits / PRs: PR 490; master 86903e62 (deletion), db609ba5 (mutant text)
