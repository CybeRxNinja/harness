# Memory

`MEMORY.md` lives at `<project>/.opencode/harness/MEMORY.md`, next to the SQLite
facts and FTS5 transcripts and above `AGENTS.md` in the precedence chain. It is
project state, not a published doc, so it is never committed. Global
`~/.harness/` holds only global skills and user config.

## It fills itself

Every live turn is captured (plugin context hook; the retired headless loop ended
each turn with `memory.capture_turn`), so nothing has to be remembered on
purpose:

- **Facts** — the turn's durable lines (decisions, root causes, migrations,
  blockers, "tests passed") are extracted and stored. Lines inside code fences,
  diff hunks and table rows are ignored; so are anything under 20 chars.
  Deduplicated on normalized text, capped by `memory.max_facts` (2000), and
  **credentials are refused** (`sk-…`, `ghp_…`, JWTs, `password: …`, PEM
  blocks) — a memory that leaks a key is worse than a forgetful one.
- **Not facts** — deliberation and fragments. A line that opens with the
  model's next move ("I'll check the log", "Let me run the suite", "Now the
  diff is posted") or that was cut off with an ellipsis is skipped, because it
  says where the work *was*, not what the next session can rely on. The plugin
  mirror applies the same rule, so a live session cannot fill the store with
  rows the Python writer would have refused.
- **Progress** — a one-line headline per turn with source `progress`, or `done`
  when the turn *verified* itself: a test/lint/typecheck command ran and came
  back clean. `blocked` when a turn reports a blocker.
- **Ledger** — a verified turn also closes the active plan's next box.
  The project's rule is that the verification
  section is the acceptance for the checkbox, so a turn that merely *says*
  "done" closes nothing. A red test run closes nothing either.

## In the sidebar

The Memory row is a briefing, not the newest six rows. Each fact is labelled by
kind — `✕ Blocked`, `⚑ Why`, `✓ Fixed`, `● Landed`, `✧ Lesson`, `◐ Now`,
`✎ Note` — and the newest of each kind is shown, blocked first, with an honest
`… +N older` for whatever does not fit. The value splits knowledge from
activity (`315 facts · 968 notes`): a note is a turn's where-did-it-get-to
headline, not something to build on, and it is never counted as a fact. When a
`risk_check` verdict is on file it leads the row (`⚠ Risk elevated`), and the
digest gives up one slot so the detail list still fits the panel.

Recall is term-based, not phrase-based: the whole turn is tokenized into up to
five terms and matched with OR, scored by how many terms hit and then by
recency, plus FTS5 over transcripts. A query with no searchable term returns
nothing on purpose — answering an unrelated question with the newest few facts
reads as recall but is only noise the caller would cite.

## Lessons are evidence-gated, not approval-gated

`memory refine` stages one evidence excerpt for a lesson. When a lesson name has
**two distinct excerpts**, `auto_refine` promotes it into `MEMORY.md` on its own
and consumes the staged rows; one excerpt stays staged for review. That is
Staged excerpts are capped at 500 rows (oldest dropped) so a bucket that never
promotes cannot grow the table forever; promotion consumes the rows it used.
`/refine`'s "2+ evidence excerpts" rule with the approval step automated by the
evidence rather than by a human. Three identical excerpts still count as one.

`MEMORY.md` is kept inside `memory.cap_lines` (default 200) by the writer:
`memory approve`, `auto_refine` and lesson promotion all go through it, and the
oldest entries are the ones dropped.

`memory.file` is `<project>/.opencode/harness/MEMORY.md` — the one location
`memory_file()` hands every reader and writer. It had drifted twice: approvals
landed in `.opencode/harness/MEMORY.md` while the precedence chain read the
project root, and the fix for that was to publish a per-project file in the
repo. Neither is right. A root `MEMORY.md` is per-project state masquerading
as a checked-in doc — it gets committed, published and then forks between
machines — while every other harness artifact already lives in
`.opencode/harness/`. The lessons file now joins them there: the same file the
chain reads, in a directory git already ignores, and `memory_file()` is the
single answer so it cannot drift again.

```bash
harness memory search "rlm mailbox"   # term recall over facts + transcripts
harness memory save --text "…"        # store one fact by hand
harness memory refine --session S --name L   # stage evidence; 2 promote it
harness memory show                   # the current MEMORY.md
harness memory prune --days 30        # drop old notes, keep decisions/progress
```

`memory prune` retires notes older than `memory.retention_days` while keeping
`lesson`, `decision`, `progress`, `blocked` and `done` — notes decay,
why-decisions and where-the-work-got-to do not. Set `memory.enabled: false` to
turn capture off entirely; recall still works.

Recall reaches the model two ways: the top-1 hint appended to the system prompt
(`recalled memory: … (verify before relying)`), and `memory_recall` as a native
opencode tool (reads the same `sessions.db` off disk) plus the plugin's
compaction brief, so a summary never swallows the durable facts.

Recall never competes with the live context. The tool is session-scoped: a
question already recalled in this session is refused (word order and
punctuation are normalized, and a narrower subset of an earlier query counts as
the same question), and a different query returns only fact lines this session
has not already seen. The session "context" hook also passes the message
history to the recall state, so a fact whose text already appears in the
session's own messages (a `memory_recall` result, the compaction brief, or a
file the model just read) is filtered out and reported as already in context
rather than repeated. Facts shorter than 24 characters are never filtered this
way — too generic to prove present. That keeps the model from paying context
twice for information it already holds. The rule the prompt states is the same one the
tool enforces: if the fact is in the conversation, a worker summary, or a file
you just read, use it and skip the recall.
