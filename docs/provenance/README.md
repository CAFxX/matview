# Provenance records

Purpose: no agent may ever be unable to tell why another agent made a claim or a decision. This directory is the in-repo memory of that: one record per non-trivial decision, one journal per agent run. Binding rules are summarised in `AGENTS.md` ("Provenance"); this file holds the conventions.

## Layout

- `INDEX.md`: one line per decision and per journal, plus the list of known missing provenance.
- `decisions/NNNN-slug.md`: one record per decision, numbered in the order recorded.
- `journal/YYYY-MM-DD-<agent-label>.md`: one file per agent run. The date is the launch date (UTC); the label is the run's description plus the first 8 characters of its agent id (the full id is in the header). Review rounds, send-backs and resumptions of a run are follow-up sections inside the same file.

Transcripts (the lead session and each agent) are kept outside the repository and can be lost. Everything a later agent needs to understand a decision must therefore be copied into these files, not referenced from them.

## Decision record template

```
# NNNN: <decision, as a sentence>
- Status: accepted | superseded by NNNN | open | reverted
- Who: <who decided: owner (date, where said), lead, an agent run (journal link)>
- When: <date, UTC>
- What: <the decision, precisely>
- Why: <the reasons, as given at the time>
- Evidence: <one bullet per claim the decision rests on. Mark each:
    VERIFIED (how: reproduction, native probe, test or commit named) or
    UNVERIFIED (only a source said so; name the source)>
- Alternatives rejected: <each, with the reason>
- Verification: <which independent, adversarial check tried to break the decision or its
    evidence, by whom, with what result; "none" when none ran>
- Journals: <links to the journal files the record rests on>
- Commits / PRs: <hashes or URLs, when landed>
```

A record is never edited to hide history: a changed decision gets a new record that supersedes the old one, and the old status line points to it.

## Journal template

```
# Journal: <description>
Header: agent id, launch time, model, who launched it, related runs.
## Brief (verbatim)            the prompt exactly as the agent received it
## Follow-up brief N (verbatim)  every later message to the agent, in order (review verdicts, send-backs)
## Work log                    the agent's own compaction summaries (verbatim) when they exist;
                               otherwise "Not recorded beyond the briefs and reports"
## Final report N (verbatim)   the text of each hand-back, de-indented only
## Review verdicts and what changed   where the verdicts are (follow-ups above, reviewer journals)
```

Rules for journal text:

- Verbatim means verbatim: no summarising, paraphrasing or tidying of briefs, follow-ups and reports. Harness `<system-reminder>` blocks (global instructions injected by the tooling) are omitted, and nothing else is.
- Secrets and tokens are redacted. The owner's personal data (name, email addresses) never enters the repository.
- No work log is invented. If the agent's own work log is not available, the journal says so.
- A run with no hand-back (stopped, interrupted, still running) says "None" under the final report.

## Missing provenance

When the reason for something cannot be found, record it; never guess a reason. Use exactly:

`PROVENANCE MISSING: <what>, re-derived on <date> by <who>`

and, when no re-derivation was possible yet, `re-derived on: not yet`. Such entries are collected in `INDEX.md`. Re-deriving means re-running the evidence (reproduction, probe, test) and writing a new decision record from that, not recalling.

## Truth rule

A claim that drives a decision is UNVERIFIED until it has both an independent confirmation (a second independent source, or a direct reproduction or probe) and an adversarial check by a separate agent that tried to break it. Where sources disagree, the record states the disagreement. Agent reports are sources like any other: "the agent said so" is UNVERIFIED.

## How the lead keeps this current

- Each merge-train PR carries the journals of the agent runs whose work it contains (fix agents, reviewers, send-backs, the assembler) and the decision records made while building it.
- A review round is a follow-up section appended to the run's journal (verdict and send-back text verbatim), or its own journal when a fresh reviewer ran.
- Commit bodies say why (the reason and the evidence), not only what.
- When a decision depends on a report, the record cites the journal file, and its Evidence section says whether the claim was reproduced.
- Records written from memory of an earlier session, rather than from a saved transcript, are labelled as such.
