# Audit findings

Store one Markdown file per stable ID, e.g. `audit/findings/SQLQ-0001.md`.
Reports link to findings; findings link to workloads, regressions, TODOs, and
PRs.

Required fields: ID/title; classification (BUG / INEFFICIENCY / DESIGN
LIMITATION / COVERAGE GAP); priority/status; first/last verified dates;
workload; source commit and generator version; exact engine/version;
schema/data profile and seed; reproduction command and minimized inputs;
original SELECT and actual generated initialization/maintenance SQL; expected
vs observed exact result or quantified cost; evidence level; DBA alternative
and equivalence argument; benchmark protocol/raw measurements/repetitions/
variance; proposed fix and permanent regression; TODO/issue/PR links;
resolution evidence and recheck commit.

A finding is not resolved merely because generated SQL changed or a test
passes. Re-run the minimized case and reassess the alternative.
