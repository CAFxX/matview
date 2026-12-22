# 0002: Keep the exact-head CI rule; master must stay green

- Status: accepted
- Who: lead, answering the owner's question (owner, 2026-12-18 06:07 UTC: "should we get rid of the exact head rule? would it help speed up work? would you still be able to guarantee that master remains green?"; then 06:08: "agree on the ci cost being the issue")
- When: 2026-12-18
- What: merges still require green CI on the exact head SHA (required check `CI success`, strict freshness, linear history); the standing rule "master MUST ALWAYS BE GREEN" is kept. The lead did not propose loosening it and left any relaxation as an explicit owner decision. Speed is sought elsewhere: fewer, bigger trains, pushing before the last review verdict so review and CI overlap, a lander watchdog, cheaper CI (round 2 CI-cost work).
- Why: the lead's reasoning (message 2026-12-18 06:07 UTC): the rule rarely costs time with one combined train PR (one head, one CI run); what slows work down is review and fix rounds, CI wall time at the roughly 20-job cap, and overnight restarts killing the lander. Without the rule the lead could not promise master stays green.
- Evidence:
  - UNVERIFIED (lead's statement): after a merge, master's own CI skips the heavy engine jobs, so a red master on PostgreSQL, MySQL or MariaDB could go unnoticed without the exact-head rule. Not re-derived by the provenance builder; `.github/workflows/ci.yml` (lines around 261-280) has push-on-master conditions that would have to be read to confirm.
  - Documented in AGENTS.md (probe dated 2026-11-17): GitHub's merge queue is not available because the repository is user-owned, and auto-merge is not supported for stacked PRs. Source is AGENTS.md; the original probe is not saved in the repo (PROVENANCE MISSING: the 2026-11-17 probe transcript).
  - UNVERIFIED (lead's statement): PR #485 needed a restack once, and its extra CI runs were avoidable local-gate failures, not rule friction (see decision 0001).
- Alternatives rejected:
  - Dropping the rule: removes the only guarantee that master is green.
  - Accepting a green CI when master advanced by commits touching disjoint files: a risk trade; the lead would not recommend it until data shows how often it matters (it "hasn't mattered" so far, lead's statement, UNVERIFIED).
- Verification: none adversarial. The owner accepted the answer and redirected effort to CI cost. A reviewer of this reasoning has not been run.
- Journals: [CI cost reduction round 2](../journal/2026-12-18-ci-cost-reduction-round-2-a7dc674d.md) (the follow-up the decision led to)
- Commits / PRs: none directly (no change to the ruleset).
