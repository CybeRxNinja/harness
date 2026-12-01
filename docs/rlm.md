# RLM kernel (headless path retired)

> Live sessions route subagents through opencode's native `subagent` tool (the
> orchestrator agent in `harness-opencode.json`); the Python pool/spawn/mailbox
> below is retired. What remains live: the `workers` table (sidebar +
> `harness doctor` via `rlm.is_terminal` / `rlm.worker_timeout`).


`py` executes in a persistent per-session namespace (pickled vars survive
compaction/resume; unpicklable values summarized). `bash` runs 10s in
foreground, then returns a background handle (`poll/output/tail`, logs in
`.opencode/harness/runs/`). Keys/DB/routing stay in the host, never in `py`
globals. Trust model: user permissions, paths jailed to project root, `socket`
blocked unless `allow_net`, shell allowlist. Durable, not a sandbox.

## Spawning

`rlm.spawn` returns an admission handle `{rlm_child_id, name, session_dir,
model, status}` immediately — results arrive through the mailbox and
`workers/<id>/result.md`, never as return values, so a parent turn never blocks
on a child. The live contract is opencode 2.3's background `subagent` tool:
exactly one `agent` role (`harness-explore`, `harness-librarian`,
`harness-plan-consultant`, `harness-plan-reviewer`, `harness-code-reviewer`,
`harness-test-engineer`, `harness-security-auditor`) per call,
with `sessionID` (not `task_id`) to continue a child; an intent `category` is a
harness label, never a provider/model string.

There is no harness thread pool in a live session, so `budgets.max_parallel`
(2) is not an enforced width: it is the wave size the orchestrator prompt asks
for, and opencode is the only thing scheduling children. Depth 1 is structural
instead of configured — every specialist agent file carries `task: deny`, so a
worker cannot spawn. The retired pool's `max_depth` setting has no reader.

## Lifecycle

| status | meaning |
|---|---|
| `queued` | admitted, row written, work submitted |
| `running` | the worker thread picked it up |
| `done` | `result.md` written and the summary posted to the mailbox |
| `error` | the backend raised; the message is in `result.md` |
| `timeout` | the backend exceeded `budgets.worker_timeout_s` (default 600s) |
| `stale` | the row still claims queued/running long after its last update |

Every exit path writes a terminal status. What ships today is
`harness/rlm.py` reduced to the read-only helpers `harness doctor` uses to
classify a row (`is_terminal`, `worker_timeout`); the rest of this file
describes the retired path.

## Mailbox

`inbox(role)` returns undelivered messages and marks them delivered, so a
parent that flushes its inbox every turn hands each child summary over exactly
once (it used to re-append the same completions forever). Pass
`mark_delivered=False` to peek. `send(sender, content, receiver_role=…)` posts to
a sibling or the parent.

Workers get `SUMMARY + DIFF` instructions (`≤4k`) and a read-only clause for
`explore`/`librarian`; `load_skills` prepends up to three skill bodies to the
system prompt, which is what makes a worker follow a project procedure.
