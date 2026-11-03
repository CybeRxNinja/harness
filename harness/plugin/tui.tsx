// Harness CLI plugin for the opencode TUI.
//
// It fills opencode's EXISTING side panel (the `sidebar.content` slot) with a
// stats/info panel — Window, Tokens, Models, Pipeline, Todo, Workers, Waits,
// Skills, Agents, Memory — and nothing else moves: no routes, no docked overlay, no replaced
// slots. It is
// built to read as part of opencode rather than bolted onto it:
//
//   * Kilo-style side-panel grammar — a section header (chevron + bold title
//     in `theme.text.base`, muted value pinned right via a spacer) with
//     justified detail rows (label left, value right, both muted) full-bleed
//     from the left edge (no `paddingLeft` indent); green/red/yellow reserved
//     for status dots, +/- diffs and window pressure;
//   * same numbers as opencode's readout (total tokens = in+out+reasoning+
//     cache read+write; window % = LAST assistant message / model.limit.context,
//     opencode's own header rule) — and the usage totals plus the Models steps
//     cover this session's `task` subagent sessions too: a child runs as a
//     SEPARATE Session.Info with its own tokens, discovered via
//     `session.sync(sid, {children:true})` + `session.family(sid)` — the same
//     set opencode's own `session.cost` sums. The Window stays this-session:
//     a context window belongs to one session, never to the family;
//   * no duplicate "Context" section — opencode already renders one — so the
//     panel adds what it doesn't show (breakdown, window size, skills, memory).
//
// Contract (probed live on opencode 2.0.11, never assumed):
//   * Lives beside server.ts in ~/.config/opencode/plugins/harness/. The loader
//     probes a plugin DIRECTORY for `server.*` and `tui.*` entrypoints and sets
//     features.tui (the flag the Plugins panel filters on) only when a tui
//     entrypoint exists.
//   * The TUI compiles this .tsx itself (JSX -> OpenTUI elements), so JSX needs
//     no imports. No static imports on purpose: the TUI bundles its own
//     solid-js and a second copy would break reactivity, so state comes from
//     `ctx.storage.memory` instead. Dynamic `import("…")` is fine; `require` and
//     `Bun` are NOT defined in this scope (`node:fs` and `bun:sqlite` resolve).
//   * `sidebar.content` receives `{sessionID}` — the ACTIVE session id.
//   * `ctx.theme.text` is `{base, muted, action, formfield, feedback{...}}`.
//   * `ctx.data.session.get(sid)` -> `{agent, model:{id,providerID,variant},
//     tokens:{input,output,reasoning,cache:{read,write}}, cost, title, …}`;
//     `ctx.data.session.cost(sid)` is opencode's own cost accessor.
//   * opencode 2.0.14 has no todo tool and writes no todos: the Todo row reads
//     the HARNESS todo space (`<project>/.opencode/harness/sessions.db`, the
//     `todos` table the server half's `todowrite` writes), and falls back to
//     the newest list in that space. Degrades to "none" on schema drift.
//   * The Workers row reads the RLM pool out of the same DB (`workers`), keyed
//     by PROJECT — `task` workers are project rows, not session rows, so a
//     worker is not this session's. It shows the persisted status plus the
//     last update; a row the server sweep retired to `timeout` keeps its age,
//     so the flip reads as history — while the active count covers only
//     queued/running rows. The authoritative stale verdict stays `harness doctor`'s.
//   * The Waits row reads the `wait` tool's countdowns out of the same DB
//     (`waits`: label + deadline + total_ms), PROJECT-wide like Workers. It auto-expands
//     while any wait is pending and hides when none is. The countdown ticks
//     every second at render time (a 1s `rev` bump over the stored deadlines —
//     no DB read per tick); rows without a total keep the plain text form.
//   * `ctx.keymap.layer(...)` throws "Keymap.Provider is missing" unless it is
//     called from inside a slot's render component, so commands are registered
//     from the `app` slot (the pattern the CLI-plugin docs use).
//   * Data stores need `sync(location)` before `list(location)` returns
//     anything, and a sync can be slow (it is the only network-touching step):
//     every scan is therefore time-boxed, so the panel always settles instead
//     of sitting on a placeholder forever.
//   * Refresh is a CHANGE PROBE, not a poll: one 500ms tick fingerprints
//     everything the panel shows with O(1) local reads (message count + the last
//     assistant row, this session's tokens/family, the state DB's mtime) and
//     does literally nothing when the fingerprint is unchanged, so the panel
//     tracks opencode's own Context rows within a tick and costs ~zero while
//     idle. Every 16th tick (8s) still runs the unconditional pass, which owns
//     the slow location stores, the time-derived rows and anything the probe
//     cannot see. One timer before, one timer after.
//
// Every step is guarded: a TUI API drift degrades to a log line, a muted row or
// a "—" value — never a broken screen and never a stuck placeholder.

type Rec = Record<string, any>

const STATE = "harness.sidebar.state"
const HARNESS_PREFIX = "harness-"
const POLL_MS = 8000
/**
 * Fast-path tick. The panel used to learn about a finished turn from the 8s
 * poll alone, so its Context numbers trailed opencode's own by up to 8s; the
 * fast path closes that to one tick (see the change probe below) and the 8s
 * poll stays as the slow safety net. It is the SAME interval, re-ticked: net
 * timer count is unchanged (one poll + the Waits tick).
 */
const FAST_MS = 500
/** Fast ticks per unconditional net pass — keeps the old 8s cadence exact. */
const NET_EVERY = Math.max(1, Math.round(POLL_MS / FAST_MS))
/** A store sync can block on the network; past this the panel shows what it has. */
const SCAN_MS = 5000
/**
 * How long the slow half keeps re-proving the location stores before it accepts
 * whatever they answered. Server-side skill seeding lands seconds after start
 * (opencode seeds on boot), so the window is wall-clock, not a try count — see
 * `slowUntil` in setup(). Past it the latch settles, which is what keeps a
 * genuinely empty setup from re-syncing forever.
 */
const SLOW_WINDOW_MS = 30_000
/** Floor between two slow RETRIES, so the window above is not spent per tick. */
const SLOW_RETRY_MS = 2000
/**
 * Times a SETTLED latch may be re-opened because the section it closed over
 * was still empty when the window expired. Seeding lands lazily, so a late
 * `populated` has to be reachable without a manual `/harness-refresh` — and
 * the budget is what keeps that recovery from becoming a retry loop.
 */
const LATE_REARMS = 1
const ROW_LIMIT = 6
/** Detail rows per section when expanded (the sidebar viewport is short). */
const DETAIL_LIMIT = 5
/**
 * Animation frame period. Deliberately slow: this is a stats panel, so one
 * moving cell should read as "live", not as a loading spinner. The tick only
 * runs while something is worth watching (a row is open, a worker/wait is
 * active or a read is in flight) and stands down entirely off-screen — an
 * idle, collapsed panel never repaints for the animation's sake.
 */
const ANIM_MS = 420

/**
 * Children a family read may fan out to. Every child costs the panel a
 * `session.get` in the probe (the change signature) and in the token merge,
 * plus a `message.list` per child in scanModels — an unbounded family made a
 * 20-worker burst cost 20 message-store walks EVERY pass (8s). Past the cap
 * the extra children are not walked and not counted: the Tokens detail says
 * how many were left out (`+N more sessions`, see familyScan), so a capped
 * total is never silently wrong — the rule DETAIL_LIMIT follows above.
 */
const FAM_CAP = 24

/**
 * opencode's internal agents run its own plumbing (conversation compaction,
 * title generation). They are not work roles a user can pick, and listing
 * them advertised capabilities nobody could spawn — while inflating the
 * "Agents available" count above the rows actually shown. Filtered at load,
 * so the count and the list can never disagree.
 */
const INTERNAL_AGENTS = new Set(["compaction", "title", "summarize", "summary"])

/** Status glyphs, shared with the server half's todo space. */
const TODO_MARKS: Rec = { completed: "●", in_progress: "◐", cancelled: "✕", pending: "○" }
const todoMark = (status: unknown) => TODO_MARKS[String(status)] ?? "○"

/**
 * Worker lifecycle glyphs (harness/rlm.py). `!` for a timed-out worker and `~`
 * for a stale one are ASCII on purpose — the status word is printed next to the
 * glyph, so the mark only has to group unfinished / failed / finished.
 */
const WORKER_MARKS: Rec = { done: "●", running: "◐", queued: "○", error: "✕", timeout: "!", stale: "~" }
const workerMark = (status: unknown) => WORKER_MARKS[String(status)] ?? "·"
/** Still-working statuses, i.e. the ones whose age is worth showing. */
const WORKER_LIVE = new Set(["queued", "running"])

/**
 * The Memory row's vocabulary: one KIND per stored fact, each with the human
 * label and glyph it renders as. Ordered by what a reader needs first — what
 * is stuck, why it is this way, what landed, where the work got to, then the
 * loose notes — so four lines are a briefing, not the newest four rows.
 *
 * Kinds are derived from the fact's own text (factKind below) because the
 * store keeps `facts(text,source,ts)` exactly as harness/memory.py writes it:
 * no schema change, and a row written by either side classifies the same.
 */
const FACT_KINDS: Array<{ kind: string; label: string; mark: string }> = [
  { kind: "blocker", label: "Blocked", mark: "✕" },
  { kind: "decision", label: "Why", mark: "⚑" },
  { kind: "fix", label: "Fixed", mark: "✓" },
  { kind: "outcome", label: "Landed", mark: "●" },
  { kind: "lesson", label: "Lesson", mark: "✧" },
  { kind: "progress", label: "Now", mark: "◐" },
  { kind: "note", label: "Note", mark: "✎" },
]
const FACT_BY_KIND: Rec = Object.fromEntries(FACT_KINDS.map((k) => [k.kind, k]))
/** Writer tags: "progress [s_123]: did the thing" (also done/blocked). */
const FACT_NOTE_RE = /^(progress|done|blocked) \[[^\]]+\]:\s*/i
/** How many fact lines the Memory detail can show (DETAIL_LIMIT minus "older"). */
const FACT_SLOTS = 4
/** Facts read per poll: enough history to find one of each kind, bounded. */
const FACT_SCAN = 120

/**
 * "how long ago" for a worker row, from its `updated` epoch SECONDS
 * (`int(time.time())` in harness/rlm.py — not milliseconds).
 *
 * Deliberately not a stale verdict: `harness doctor` owns that rule
 * (`budgets.worker_timeout_s` × 2), and a second definition here would drift
 * from it. `◐ build:panel · running 42m` says the same thing honestly.
 */
function age(updated: unknown): string {
  const t = Number(updated ?? 0)
  if (!Number.isFinite(t) || t <= 0) return ""
  const secs = Math.max(0, Math.round((Date.now() - t * 1000) / 1000))
  if (secs < 60) return `${secs}s`
  if (secs < 3600) return `${Math.round(secs / 60)}m`
  // Days past two, not "242h": a memory row's age should read like a date
  // range, and a long-running worker's age stops being measured in hours too.
  if (secs < 48 * 3600) return `${Math.round(secs / 3600)}h`
  return `${Math.round(secs / 86400)}d`
}

/**
 * "time left" for a wait row, from its `deadline` epoch MILLISECONDS (the
 * server half's `wait` tool stores Date.now() + timeout_s * 1000 — not the
 * workers' epoch seconds above). Past-due reads as "due": the record is
 * removed on expiry, so this only covers the race between the last poll and
 * the delete. Remainders are zero-padded so the column stays put at ~44 wide.
 */
function left(deadline: unknown): string {
  const ms = Number(deadline ?? 0) - Date.now()
  if (!Number.isFinite(ms) || ms <= 0) return "due"
  const s = Math.ceil(ms / 1000)
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m${String(s % 60).padStart(2, "0")}s`
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}m`
}

/**
 * Grace past the deadline during which a row still reads as "due": the server
 * half removes the record on expiry, so this only covers the race between the
 * last poll and the delete. Rows older than this are hidden outright (see
 * readProjectState) — a killed wait whose row was never removed can never
 * linger in the panel past this.
 */
const WAIT_GRACE_MS = 5000

/**
 * opencode's skill store namespaces the seeded skills (`harness-spec-driven-
 * development`), but the panel is ~44 columns wide and the namespace is the
 * same for every row — so the row shows the skill itself (`spec-driven-
 * development`). Only the display is shortened; ids keep the prefix.
 */
const shortSkill = (id: unknown) => String(id ?? "").replace(/^harness-/, "")

const log = (m: string) => console.error(`[harness tui] ${m}`)
const short = (e: unknown) => (e instanceof Error ? e.message : String(e)).slice(0, 140)

/**
 * One colour grammar for every `fg`: HEX, never a colour NAME.
 *
 * A plugin slot is a live subtree, so a colour that changes after mount is a
 * property UPDATE on an existing text node — and opencode 2.1.1's update path
 * rejects colour names that its create path accepted: the Window row's tint
 * (`th.muted` -> `ok`, whose floor was the literal "green") took the whole
 * sidebar down with `harness crashed in slot sidebar.content: undefined is not
 * an object (evaluating 'e.length')`. Measured on 2.1.1: `th.muted` -> a theme
 * hex and hex -> hex both update fine, `th.muted` -> "green" crashes, and
 * pinning the colour so it never updates makes the panel render again. So a
 * theme colour passes through only when it is already a colour literal, a
 * well-known name is mapped to its hex, and anything else lands on the floor.
 */
const NAMED_HEX: Record<string, string> = {
  black: "#000000",
  white: "#ffffff",
  gray: "#808080",
  grey: "#808080",
  silver: "#c0c0c0",
  red: "#ff5f5f",
  green: "#5fd75f",
  yellow: "#ffd75f",
  blue: "#5f87ff",
  magenta: "#ff5fd7",
  cyan: "#5fd7d7",
}
const col = (v: unknown, floor: string): string => {
  if (typeof v === "string") {
    const s = v.trim()
    if (/^#([0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(s)) return s
    if (/^rgba?\(/i.test(s)) return s
    const named = NAMED_HEX[s.toLowerCase()]
    if (named) return named
  }
  return floor
}
/** One log line per failing thunk: a repaint must not spam the host log. */
const loggedFailures = new Set<string>()

/** 12345 -> "12,345" (opencode's own readout uses toLocaleString) */
function fmt(n: unknown): string {
  const v = Math.round(Number(n ?? 0))
  if (!Number.isFinite(v)) return "0"
  return v.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",")
}

/** 9603 -> "9.6k" (row-sized) */
function kfmt(n: unknown): string {
  const v = Number(n ?? 0)
  if (!Number.isFinite(v) || v <= 0) return "0"
  if (v < 1000) return String(Math.round(v))
  if (v < 1_000_000) return `${(v / 1000).toFixed(1)}k`
  return `${(v / 1_000_000).toFixed(1)}m`
}

/** 9603 -> "9,603" — full precision where there is room (detail rows, chip). */
function numfmt(n: unknown): string {
  return Number.isFinite(Number(n)) ? fmt(n) : "0"
}

function cut(value: unknown, max: number): string {
  const s = String(value ?? "").replace(/\s+/g, " ").trim()
  return s.length <= max ? s : `${s.slice(0, Math.max(1, max - 1))}…`
}

/**
 * Pack (text, fg) pairs for the segmented line renderer — one colour per
 * token (a mark, a path, a count) inside a single row line.
 */
const segs = (parts: Array<[string, string]>) => parts.map(([text, fg]) => ({ text, fg }))

/**
 * cut() at a word boundary instead of mid-word: the Memory rows showed
 * "progress [s_5526202c]: [mock:…" — cut at 30 cols mid-token, six times
 * over. Falls back to a hard cut for one long token with no space to break.
 */
function wcut(value: unknown, max: number): string {
  const s = String(value ?? "").replace(/\s+/g, " ").trim()
  if (s.length <= max) return s
  const head = s.slice(0, Math.max(1, max - 1))
  const i = head.lastIndexOf(" ")
  return (i > 0 ? head.slice(0, i) : head) + "…"
}

/**
 * Split a detail line into [left, right] at the first " · " (or ": ") so the
 * row renders Kilo-justified: label left, value right on the same line. No
 * separator — a single left-aligned line. Splits the RAW line first, then
 * budgets truncation: the right stat is NEVER cut while the left name yields
 * with `max(10, 40 - v.length - 3)` (room for the separator + full stat,
 * floor 10 so the name never vanishes).
 */
function splitRow(l: string): [string, string] {
  let i = l.indexOf(" · ")
  if (i >= 0) {
    const v = l.slice(i + 3)
    const k = l.slice(0, i)
    return [wcut(k, Math.max(10, 40 - v.length - 3)), v]
  }
  i = l.indexOf(": ")
  if (i >= 0) {
    const v = l.slice(i + 2)
    const k = l.slice(0, i + 1)
    return [wcut(k, Math.max(10, 40 - v.length - 3)), v]
  }
  return [wcut(l, 40), ""]
}

/**
 * Which KIND a stored fact is, from the text it was written with.
 *
 * Used to be: every row printed bare, cut at 30 cols, so the Memory list read
 * as one undifferentiated pile of `Posted both. Updating the…` fragments — a
 * decision, a blocker and a stray note all looked identical. The classifiers
 * are the same vocabulary harness/memory.py captures with (IMPORTANT_MARKERS),
 * so a fact keeps the meaning it was stored under.
 */
function factKind(text: unknown): string {
  const s = String(text ?? "").trim()
  const note = FACT_NOTE_RE.exec(s)
  // A writer note: progress/done are activity, blocked is a real blocker.
  if (note) return note[1].toLowerCase() === "blocked" ? "blocker" : "progress"
  if (/^error\b/i.test(s)) return "blocker"
  if (/^lesson\b/i.test(s)) return "lesson"
  if (/^(decision|decided)\b/i.test(s) || /\bdecision:/i.test(s)) return "decision"
  if (/^root cause\b/i.test(s) || /^(fix|fixed)\b/i.test(s)) return "fix"
  if (/^(blocker|blocked|blocking)\b/i.test(s)) return "blocker"
  if (/^(verified|tests? )/i.test(s) || /\b(tests? (passed|failed|pass|fail)|regression|traceback)\b/i.test(s)) {
    return "outcome"
  }
  return "note"
}

/**
 * What the fact SAYS, minus what the row already prints: the writer's
 * `progress [session]:` tag and the fact's own `Decision:`-style marker. The
 * label column carries the kind, so repeating it in the body wastes columns.
 */
function factBody(text: unknown): string {
  return String(text ?? "")
    .replace(FACT_NOTE_RE, "")
    .replace(
      /^(decision|decided|why|root cause|fix|fixed|blocker|blocked|blocking|verified|lesson|note|error)\s*:\s*/i,
      "",
    )
    .trim()
}

/**
 * The Memory detail as a short BRIEFING: one line per meaningful fact, newest
 * first within each kind, kinds in FACT_KINDS order (blocked → why → fixed →
 * landed → lesson → now → note). Round-robin across kinds so four slots show
 * four different things instead of four progress notes, then an honest
 * `… +N older` line when the store holds more than the row can print.
 *
 * `total` is the real on-disk count (the read window is capped at
 * FACT_SCAN), so the remainder never lies. Duplicate bodies collapse: the
 * writer dedupes exact text, but a note repeated with a new session tag is
 * still the same thing to read. No age column: the panel is 37 cells wide,
 * and a timestamp cost ~4 cells of the sentence — the sentence is the point.
 */
function digestFacts(rows: Rec[], total = rows.length, slots = FACT_SLOTS): string[] {
  const byKind = new Map<string, string[]>()
  const seen = new Set<string>()
  for (const r of rows) {
    const raw = String(r?.text ?? "")
    const body = factBody(raw)
    if (!body) continue
    const kind = factKind(raw)
    const meta = FACT_BY_KIND[kind] ?? FACT_BY_KIND.note
    const key = `${kind}:${body.toLowerCase()}`
    if (seen.has(key)) continue
    seen.add(key)
    // A fact may itself contain " · ": the row renderer would read that as its
    // label/value split and right-pin the tail, so neutralise it in the body.
    const line = `${meta.mark} ${String(meta.label).padEnd(7)} ${wcut(body.replace(/ · /g, " — "), 26)}`
    const bucket = byKind.get(kind)
    if (bucket) bucket.push(line)
    else byKind.set(kind, [line])
  }
  const order = FACT_KINDS.map((k) => k.kind).filter((k) => byKind.has(k))
  const take = Math.max(1, Math.min(FACT_SLOTS, Number(slots) || FACT_SLOTS))
  const lines: string[] = []
  for (let i = 0; lines.length < take; i++) {
    let any = false
    for (const kind of order) {
      const bucket = byKind.get(kind) ?? []
      if (i >= bucket.length) continue
      any = true
      if (lines.length < take) lines.push(bucket[i])
    }
    if (!any) break
  }
  if (total > lines.length) lines.push(`… +${total - lines.length} older`)
  return lines
}

/**
 * NEXT-LESSON HELPERS — pure and self-contained (no fs, no sqlite, no Bun
 * global) so tests/test_tui_kilo.py can slice this block out and run it under
 * plain node with a scratch MEMORY.md fixture. They make the Next step speak
 * with the project's durable experience, and answer "is the loaded panel older
 * than the file on disk".
 */

/**
 * Where the lessons file lives: MEMORY.md BESIDE the state DB the panel
 * already opens — the same <root>/.opencode/harness/ shape cli.py:114 and
 * doctor.py:102 resolve through memory_file()/state_file(). Deliberately the
 * sibling of stateDb(directory) below, never a second guess at the location.
 */
function memoryPath(directory: string): string {
  return `${directory}/.opencode/harness/MEMORY.md`
}

/** Below this many shared terms a lesson is unrelated — never surface it. */
const LESSON_MIN_OVERLAP = 2
/** Column budget for the one lesson line (word-boundary cut, via wcut). */
const LESSON_MAX_COLS = 60
/** Parse at most this many entries, so a bloated MEMORY.md costs one cap. */
const LESSON_SCAN_LINES = 60

/** Lowercased, punctuation-split terms worth matching (>2 chars, deduped). */
function lessonTerms(s: unknown): string[] {
  const out: string[] = []
  for (const w of String(s ?? "").toLowerCase().split(/[^a-z0-9]+/)) {
    if (w.length > 2 && !out.includes(w)) out.push(w)
  }
  return out
}

/** The leading `[tag]` of a lesson entry (MEMORY.md writes `- [name] body`). */
function lessonTag(line: string): string {
  const m = /^\s*\[([^\]]+)\]/.exec(String(line ?? ""))
  return m ? m[1].toLowerCase() : ""
}

/** Lesson ENTRY lines from MEMORY.md text: `- ` markers only, newest capped. */
function lessonLines(text: unknown): string[] {
  const out: string[] = []
  for (const raw of String(text ?? "").split("\n")) {
    if (!raw.startsWith("- ")) continue
    const line = raw.slice(2).trim()
    if (line) out.push(line)
  }
  return out.slice(-LESSON_SCAN_LINES)
}

/**
 * The single most relevant durable lesson to the work at hand, or "" when
 * none qualifies. Scores every entry by term overlap against `query` (the
 * Next-step text joined with the first active todo) and returns the best ONLY
 * when at least LESSON_MIN_OVERLAP terms are shared — an unrelated lesson is
 * never dressed up as relevant. An obvious duplicate marker (a repeated
 * leading [tag]) collapses to one entry. The winner is cut at a word boundary
 * via wcut, never a truncated-mid-word line.
 */
function pickLesson(lessons: string[], query: string): string {
  const q = lessonTerms(query)
  if (!q.length) return ""
  const seenTag = new Set<string>()
  let best = ""
  let bestScore = 0
  for (const line of lessons) {
    const tag = lessonTag(line)
    if (tag && seenTag.has(tag)) continue // a repeated tag is one lesson
    if (tag) seenTag.add(tag)
    const score = lessonTerms(line).reduce((n, t) => (q.includes(t) ? n + 1 : n), 0)
    if (score > bestScore) {
      bestScore = score
      best = line
    }
  }
  if (bestScore < LESSON_MIN_OVERLAP) return ""
  return wcut(best, LESSON_MAX_COLS)
}

/**
 * Is the loaded panel older than the file on disk? True when the plugin
 * file's mtime is NEWER than this process started — i.e. opencode's
 * long-lived server/TUI is running pre-restart code while the files on disk
 * are already newer (the "correct on disk, stale in memory" trap). mtime/start
 * are injected (ms) so this is a pure, testable expression; the caller supplies
 * fs.stat + process uptime. A non-finite mtime (stat unavailable) is the
 * silent-skip branch — false, never a crash the setup has to catch.
 */
function isStaleFile(mtimeMs: number, startMs: number): boolean {
  return Number.isFinite(mtimeMs) && Number.isFinite(startMs) && mtimeMs > startMs
}

/**
 * A usage bar for the context window. Always shows at least one cell for any
 * non-zero usage: rounding 1% of eight cells to zero would read as "unused".
 */
function bar(pct: number, cells = 8): string {
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0))
  let filled = Math.round((clamped / 100) * cells)
  if (clamped > 0 && filled < 1) filled = 1
  return `${"█".repeat(filled)}${"░".repeat(cells - filled)}`
}

/**
 * ANIMATION KIT — pure, dependency-free, hex-only.
 *
 * The panel is a readout, not a wall of text: a colour that SHIFTS with the
 * number (pressure, progress) is read faster than a word, and one moving cell
 * is the difference between "a screenshot" and "a live thing". Everything
 * here is a pure function of the caller's frame counter and values — no timer,
 * no state, no host call — so the helpers can be sliced out and exercised in a
 * plain JS runtime, and a repaint can never leave one behind.
 *
 * HEX ONLY, for the reason `col` documents: a colour NAME on a live `fg`
 * unmounted the whole sidebar on opencode 2.1.1. `mixHex`/`heat`/`gradient`
 * always answer a `#rrggbb` string, and `bar`-style glyph strings keep their
 * exact cell width so a right-pinned value never shifts the row.
 */

/** "#abc" | "#aabbcc" -> [r,g,b]; null for anything else (never throws). */
function hexRgb(hex: string): [number, number, number] | null {
  const s = String(hex ?? "").trim().replace(/^#/, "")
  if (!/^([0-9a-f]{3}|[0-9a-f]{6})$/i.test(s)) return null
  const full = s.length === 3 ? s.split("").map((c) => c + c).join("") : s
  return [parseInt(full.slice(0, 2), 16), parseInt(full.slice(2, 4), 16), parseInt(full.slice(4, 6), 16)]
}

const byteHex = (n: number) =>
  Math.max(0, Math.min(255, Math.round(Number(n) || 0))).toString(16).padStart(2, "0")

/** Linear blend between two hex colours; `t` is clamped to 0..1. */
function mixHex(a: string, b: string, t: number): string {
  const x = hexRgb(a)
  const y = hexRgb(b)
  if (!x || !y) return x ? a : "#ffffff"
  const k = Math.max(0, Math.min(1, Number.isFinite(t) ? t : 0))
  return "#" + x.map((v, i) => byteHex(v + (y[i] - v) * k)).join("")
}

/**
 * Green -> amber -> red for a 0..100 pressure reading. The number is the truth;
 * the tint only makes it legible from across the room, so a low value never
 * gets a warning colour and 100% is unmistakably red.
 */
function heat(pct: number): string {
  const p = Math.max(0, Math.min(100, Number(pct) || 0))
  return p <= 50 ? mixHex("#5fd75f", "#ffd75f", p / 50) : mixHex("#ffd75f", "#ff5f5f", (p - 50) / 50)
}

/**
 * Animated progress bar: same cells and width as bar(), plus one head cell
 * ("▓") that travels across the filled run. At the panel's animation rate
 * (ANIM_MS) this reads as a slow scan; the width never changes (a right-pinned
 * value must not shift), 0% is still all "░", and the head is simply absent
 * whenever it lands past the filled run — so a full bar is still unmistakable.
 */
function abar(pct: number, cells = 8, frame = 0): string {
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0))
  const n = Math.max(1, Math.round(Number(cells) || 8))
  let filled = Math.round((clamped / 100) * n)
  if (clamped > 0 && filled < 1) filled = 1
  if (clamped >= 100) return "█".repeat(n)
  const head = filled > 0 ? Math.abs(Math.floor(Number(frame) || 0)) % (filled + 2) : -1
  let out = ""
  for (let i = 0; i < n; i++) out += i >= filled ? "░" : i === head ? "▓" : "█"
  return out
}

/** Sparkline glyphs, quietest to tallest. */
const SPARK = ["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"]

/**
 * A sparkline over the last N readings, normalised to its own maximum (a tiny
 * turn still shows a shape instead of a flat row of dots). Zero readings keep
 * the quietest cell, and an empty series renders nothing at all.
 */
function spark(values: number[]): string {
  const rows = (Array.isArray(values) ? values : []).map((v) => Math.max(0, Number(v) || 0))
  if (!rows.length) return ""
  const max = Math.max(...rows)
  return rows
    .map((v) => SPARK[max > 0 ? Math.min(SPARK.length - 1, Math.round((v / max) * (SPARK.length - 1))) : 0])
    .join("")
}

/** Braille spinner frames for an in-flight read. */
const SPIN = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
const spin = (frame: number) => SPIN[Math.abs(Math.floor(Number(frame) || 0)) % SPIN.length]

/**
 * One hex accent per section: colour carries identity (which row am I looking
 * at) before it carries decoration, so the panel is scannable at a glance.
 * Fixed hex rather than theme picks on purpose — the theme only ships a
 * handful of text colours, and a readout that borrows them all ends up one
 * flat grey. Every value here is a literal `#rrggbb`.
 */
const ACCENT: Record<string, string> = {
  next: "#ff5fd7",
  window: "#5fd7ff",
  tokens: "#5f87ff",
  models: "#c77dff",
  pipeline: "#8bd75f",
  todo: "#5fd75f",
  workers: "#ffd75f",
  waits: "#ff9f5f",
  files: "#5fd7a7",
  skills: "#5fd7ff",
  agents: "#7dd3fc",
  memory: "#c77dff",
}

/** Brand wordmark: a hue wheel walked one cell per animation frame. */
const BRAND = ["#ff5fd7", "#c77dff", "#8b7dff", "#5f87ff", "#5fd7ff", "#5fd7a7", "#5fd75f", "#ffd75f"]
function gradient(text: string, frame = 0): Array<{ text: string; fg: string }> {
  const k = Math.floor(Number(frame) || 0)
  return Array.from(String(text ?? "")).map((ch, i) => ({
    text: ch,
    fg: BRAND[(((i + k) % BRAND.length) + BRAND.length) % BRAND.length],
  }))
}

/**
 * The platform's "show me this folder" command. The panel is a terminal app,
 * so opening a directory means handing it to the desktop: `open` on macOS,
 * `explorer.exe` on Windows, `xdg-open` everywhere else. Pure and injected so
 * the mapping is testable without spawning anything.
 */
function explorerCmd(path: string, platform?: string): string[] {
  const dir = String(path ?? "")
  const os = String(platform ?? (typeof process !== "undefined" ? process.platform : "linux"))
  if (os === "darwin") return ["open", dir]
  if (os === "win32") return ["explorer.exe", dir]
  return ["xdg-open", dir]
}

/**
 * Elapsed/total share of a wait row for its progress bar, reusing bar() (the
 * Window usage-bar precedent): 0% at record time, 100% at deadline. Returns
 * -1 when the row carries no usable total — pre-migration rows or a drifted
 * table — so the caller falls back to the current text form.
 */
function waitPct(row: Rec): number {
  const total = Number(row?.total ?? row?.total_ms ?? 0)
  const deadline = Number(row?.deadline ?? 0)
  if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(deadline) || deadline <= 0) return -1
  const elapsed = total - Math.max(0, deadline - Date.now())
  return Math.max(0, Math.min(100, (elapsed / total) * 100))
}

/**
 * Trailing cell of a wait row. Without a total it is the old ` left` (the
 * fallback is byte-identical); with one the 8-cell bar replaces the word —
 * 5 cells saved toward the 32-col detail budget — reading `◐ demo · 28s ██░░`.
 */
function waitTail(row: Rec): string {
  const pct = waitPct(row)
  if (pct < 0) return " left"
  return ` ${bar(pct, 8)}`
}

/**
 * A session/message `model` is `{id, providerID, variant}` or a bare string.
 * Returns "provider/id" — the shape the context lookup expects.
 */
function modelId(value: unknown): string {
  if (!value) return ""
  if (typeof value === "string") return value
  const v = value as Rec
  const id = String(v.id ?? v.modelID ?? "")
  const prov = String(v.providerID ?? "")
  if (!id) return prov
  return prov ? `${prov}/${id}` : id
}

/** "opencode/muse-spark" -> ["opencode", "muse-spark"] */
function splitModel(value: unknown): [string, string] {
  const id = String(value ?? "")
  const i = id.indexOf("/")
  return i < 0 ? ["", id] : [id.slice(0, i), id.slice(i + 1)]
}

/** Total tokens the way opencode counts them (input+output+reasoning+cache). */
function totalTokens(tokens: Rec | null): number {
  if (!tokens) return 0
  const cache = tokens.cache ?? {}
  return (
    Number(tokens.input ?? 0) +
    Number(tokens.output ?? 0) +
    Number(tokens.reasoning ?? 0) +
    Number(cache.read ?? 0) +
    Number(cache.write ?? 0)
  )
}

/**
 * ms epoch, or 0 when the value is unusable. Seconds-shaped values normalize
 * to ms: ms now is ~1.8e12 and seconds ~1.8e9, so anything below 1e11 can only
 * be seconds — without this a seconds shape would read a 1000x rate.
 */
function asMs(v: unknown): number {
  const n = Number(v ?? 0)
  if (!Number.isFinite(n) || n <= 0) return 0
  return n < 1e11 ? n * 1000 : n
}

/**
 * The turn opencode's own footer rate covers: the trailing run of assistant
 * messages after the last non-assistant one. The shipped TUI slices the
 * transcript at the previous user/synthetic/idle message and rates the
 * assistant tail (`$a` beside the assistant footer); a transcript with no
 * user message yet is one turn from the start. Reads ONLY messages the panel
 * already lists — never a new call.
 */
function lastTurn(msgs: Rec[]): Rec[] {
  const turn: Rec[] = []
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i]
    if (String(m?.role ?? m?.type) !== "assistant") break
    turn.unshift(m)
  }
  return turn
}

/**
 * Tokens/sec the way opencode's own footer computes it (the `$a` beside the
 * assistant footer in the shipped opencode binary, v2.0.24): the turn's
 * output+reasoning tokens over its summed per-message generation durations
 * (streamed−created, ms -> s). Input and cache tokens never enter the
 * numerator, and tool-wait/idle gaps (completed−streamed, between messages)
 * never enter the denominator — the old wall-span rate counted both and read
 * ~36x high live (2,267 vs opencode's 63 tok/s on the same session; verified
 * against a live opencode session database, where time.created/streamed/
 * completed are ms and assistant rows carry input+cache.read in the 10-100k
 * range against ~100 output tokens). A turn with no streamed timestamp, no
 * output, or no positive duration reads "" so the Window header renders
 * exactly as before instead of noise.
 */
function turnRate(turn: Rec[]): string {
  if (!turn.length) return ""
  let toks = 0
  let ms = 0
  for (const m of turn) {
    const t = m?.time && typeof m.time === "object" ? (m.time as Rec) : null
    const streamed = asMs(t?.streamed)
    if (!(streamed > 0)) return ""
    const created = asMs(t?.created)
    toks += Number(m?.tokens?.output ?? 0) + Number(m?.tokens?.reasoning ?? 0)
    ms += Math.max(0, streamed - (created > 0 ? created : streamed))
  }
  if (!(toks > 0) || !(ms > 0) || !Number.isFinite(ms)) return ""
  return `${fmt(Math.round(toks / (ms / 1000)))} tok/s`
}

/** Normalize whatever a data store hands back into an array. */
function asArray(listed: any): Rec[] {
  for (const c of [listed, listed?.data, listed?.items, listed?.value]) {
    if (Array.isArray(c)) return c
    for (const inner of [c?.data, c?.items]) if (Array.isArray(inner)) return inner
  }
  return []
}

/**
 * Time-box a promise that may block: `true` when it settled in time, `false`
 * when the time-box won (the slow path keeps running in the background — the
 * caller just stops waiting). A rejection counts as settled: it finished, it
 * just failed. Callers that only need the wait to end ignore the value.
 *
 * The box timer is released the moment the promise settles. A race leaves its
 * loser pending for the whole window, and one pass boxes four store syncs, so
 * without this the panel kept a handful of 5s timers alive between passes.
 */
function settle(p: any, ms: number): Promise<boolean> {
  let box: any = null
  return Promise.race([
    Promise.resolve(p).then(() => true).catch(() => true),
    new Promise<boolean>((resolve) => {
      box = setTimeout(() => resolve(false), ms)
    }),
  ]).finally(() => {
    try {
      if (box !== null) clearTimeout(box)
    } catch {
      /* already fired */
    }
  })
}

/**
 * This session plus its DIRECT subagent sessions, plus how many children were
 * left out past FAM_CAP. The `task` tool's children run as SEPARATE opencode
 * sessions with their own `tokens`/`cost` rows, so a readout built from
 * `session.get(sid)` alone dropped everything the workers spent — the "tokens
 * do not account for the sub-agents" bug.
 *
 * `session.family(sid)` is opencode's own accessor for this set (the one its
 * `session.cost` sums for a root row). It stays empty until a
 * `session.sync(sid, {children:true})` has discovered the children, so this
 * always includes the active session and degrades to "just me" while
 * discovery is in flight — never to zero.
 *
 * The children are CAPPED (FAM_CAP): this walk runs a `session.get` per
 * family member on every pass, and callers fan a `message.list` out per
 * child — an unbounded family turned a 20-worker burst into 20 store walks
 * every 8s. The overflow count rides along so the Tokens detail can state
 * the remainder: a capped family must never read as the whole one.
 */
function familyScan(data_: Rec, sid: string): { ids: string[]; hidden: number } {
  if (!sid) return { ids: [], hidden: 0 }
  let fam: string[] = []
  try {
    fam = asArray(data_?.session?.family?.(sid)).map((r: Rec) => String(r ?? "")).filter(Boolean)
  } catch {
    /* API drift: fall back to a solo session */
  }
  const kids: string[] = []
  for (const id of fam) {
    if (id === sid) continue
    try {
      // family() answers for the TREE ROOT, so a subagent session opened in
      // the TUI must not inherit its siblings' usage: direct children only
      // (depth is 1 — subagents carry `task: deny`).
      if (String(data_?.session?.get?.(id)?.parentID ?? "") === sid) kids.push(id)
    } catch {
      /* info row not loaded yet */
    }
  }
  return { ids: [sid, ...kids.slice(0, FAM_CAP)], hidden: Math.max(0, kids.length - FAM_CAP) }
}

/** The family ids alone; callers that must explain a cap use familyScan. */
function familyIds(data_: Rec, sid: string): string[] {
  return familyScan(data_, sid).ids
}

/**
 * Agents this session actually ran: the session's selected agent plus the
 * agent of every direct subagent session in the family. Read from rows the
 * panel already loads (`session.get` per family id), so "used" costs no extra
 * sync — and it never dresses the whole installed roster up as activity.
 */
function usedAgents(data_: Rec, sid: string): string[] {
  const out: string[] = []
  const add = (v: unknown) => {
    const s = String(v ?? "").trim()
    if (s && !out.includes(s)) out.push(s)
  }
  try {
    add(data_?.session?.get?.(sid)?.agent)
  } catch {
    /* info row not loaded yet */
  }
  for (const id of familyIds(data_, sid).slice(1)) {
    try {
      add(data_?.session?.get?.(id)?.agent)
    } catch {
      /* child info not loaded yet */
    }
  }
  return out
}

// Project-local only: a $HOME probe here recalled a different project's facts
// (state_dir() in harness/paths.py is always <root>/.opencode/harness).
// One file holds both the fact store and the todo space — it is the DB the
// Python core owns, not the TUI's business to relocate.
function stateDb(directory: string): string {
  return `${directory}/.opencode/harness/sessions.db`
}

/**
 * Effective stage plan → compact sidebar lines (document: harness/pipeline.py).
 * Kept narrow on purpose: the row's job is order, skip state, workers and the
 * trigger set, and detail lines truncate rather than wrap in the panel.
 */
function pipelineLines(doc: Rec): string[] {
  const stages: Rec[] = Array.isArray(doc?.stages) ? doc.stages : []
  if (!stages.length) return []
  const source = doc?.sources?.project ? "project"
    : doc?.sources?.user ? "user" : "defaults"
  const lines = [`source ${source} · spawns ${Number(doc?.max_spawns ?? 0)}`]
  // The owner's one model choice is part of the plan (every worker runs it at
  // the role's variant). Keeping it in the row is what makes a `models.model`
  // change visible: the config stamp already covers that file, so the next
  // pass re-reads the document rather than serving the old plan.
  const model = String(doc?.model ?? "").trim()
  lines.push(model ? `model ${wcut(model, 34)}` : "model auto (tier router)")
  // Panel roles are prefixed with their stage; dropping that prefix is what
  // keeps the plan stage's two workers inside one row (`consultant+reviewer`).
  const names = (list: unknown[]) => list.map(String)
    .map((n) => n.replace(/^plan-/, "")).join("+")
  for (const s of stages) {
    const id = String(s?.id ?? "?")
    const order = Number(s?.order ?? lines.length)
    if (s?.enabled === false) {
      lines.push(`${order} ${id} · skipped`)
      continue
    }
    let line = `${order} ${id} · ` + (Array.isArray(s?.workers) && s.workers.length
      ? names(s.workers) : "no spawn")
    if (Array.isArray(s?.optional) && s.optional.length) line += ` (+${names(s.optional)})`
    lines.push(line)
  }
  const council = (plan: Rec | undefined): string => {
    const c = plan?.council
    return c === false ? "off" : c === true ? "always" : "auto"
  }
  const plan = stages.find((s) => String(s?.id) === "plan")
  const triggers = (Array.isArray(doc?.plan_when) ? doc.plan_when : [])
    .map((t) => String(t?.id ?? t)).filter(Boolean)
  if (plan?.enabled === false) {
    lines.push("plan off")
  } else if (plan?.enabled === true) {
    lines.push(`plan always · council ${council(plan)}`)
  } else if (!triggers.length) {
    lines.push("plan never automatic")
  } else {
    lines.push(`plan auto · council ${council(plan)}`)
    const rest = triggers.length > 2 ? ` (+${triggers.length - 2})` : ""
    lines.push(`when ${triggers.slice(0, 2).join(", ")}${rest}`)
  }
  for (const s of stages) {
    const note = String(s?.note ?? "").trim()
    if (note) lines.push(`note ${String(s?.id)}: ${wcut(note, 34)}`)
  }
  return lines
}

/**
 * The project's effective plan, read ONCE per config state. `harness pipeline
 * --json` owns defaults, layering and validation; the sidebar only formats its
 * answer, so the panel can never show a plan the orchestrator was not given.
 * The key is the directory plus the mtimes of every file the plan reads
 * (project file, ancestor overrides, user layer, and opencode's own config —
 * the plan's default model comes from it), so editing config refreshes the row
 * on the next pass without one process per poll.
 */
let pipelineCache: { key: string; lines: string[]; value: string } | null = null

function pipelineStamp(directory: string, fs: any): string {
  if (!fs?.statSync) return ""
  const parts: string[] = []
  const stamp = (path: string) => {
    try {
      const st = fs.statSync(path)
      parts.push(`${path}:${st.mtimeMs}:${st.size}`)
    } catch {
      /* absent: the plan reads defaults for that layer */
    }
  }
  const home = String(process.env.HOME ?? "")
  if (process.env.HARNESS_HOME) stamp(`${process.env.HARNESS_HOME}/harness.jsonc`)
  else if (home) stamp(`${home}/.harness/harness.jsonc`)
  // With `models.model` empty the plan's model is opencode's own `model`, so
  // that file moving must refresh the row too (user layer, then the project).
  const xdg = String(process.env.XDG_CONFIG_HOME ?? "")
  stamp(`${xdg || `${home}/.config`}/opencode/opencode.json`)
  stamp(`${directory}/opencode.json`)
  let cur = directory.replace(/\/+$/, "") || "/"
  for (let i = 0; i < 40; i++) {
    stamp(`${cur}/.opencode/harness.jsonc`)
    if (!home || cur === home) break
    const up = cur.split("/").slice(0, -1).join("/") || "/"
    if (up === cur) break
    cur = up
  }
  return parts.join("|")
}

async function pipelinePlan(directory: string): Promise<{ lines: string[]; value: string }> {
  let fs: any = null
  try {
    fs = await import("node:fs")
  } catch {
    fs = null
  }
  const key = `${directory}|${pipelineStamp(directory, fs)}`
  if (pipelineCache !== null && pipelineCache.key === key) return pipelineCache
  let doc: Rec | null = null
  await settle((async () => {
    try {
      if (typeof Bun === "undefined" || typeof Bun.spawn !== "function") return
      const proc = Bun.spawn(
        ["python3", "-m", "harness", "--root", directory, "pipeline", "--json"],
        { stdout: "pipe", stderr: "ignore" },
      )
      const [text, code] = await Promise.all([new Response(proc.stdout).text(), proc.exited])
      if (code === 0) doc = JSON.parse(text)
    } catch {
      /* no python, harness not installed, bad JSON: say unavailable */
    }
  })(), SCAN_MS)
  const got: Rec = (doc as unknown as Rec) || {}
  const stages = Array.isArray(got.stages) ? got.stages : []
  const lines = stages.length ? pipelineLines(got) : []
  const out = {
    lines: lines.length ? lines
      : ["`harness pipeline` answered nothing — run it from a shell"],
    value: stages.length
      ? `${stages.length} stage${stages.length === 1 ? "" : "s"} · ` +
        `${Number(got.max_spawns ?? 0)} spawns`
      : "unavailable",
  }
  pipelineCache = { key, ...out }
  return out
}

const HarnessTui = {
  id: "harness",

  setup(ctx: Rec) {
    if (!ctx?.ui || typeof ctx.ui.slot !== "function") {
      log("ui.slot unavailable on this opencode version — TUI views skipped")
      return
    }

    // opencode's own sidebar palette. `base` is the label colour and `muted`
    // the value colour in its rows; `action` marks an interactive row.
    const th = {
      base: col(ctx?.theme?.text?.base, "#ffffff"),
      muted: col(ctx?.theme?.text?.muted, "#808080"),
      accent: col(ctx?.theme?.text?.action ?? ctx?.theme?.text?.accent ?? ctx?.theme?.categorical?.[0], "#ff5fd7"),
      warn: col(ctx?.theme?.text?.feedback?.warning ?? ctx?.theme?.text?.warning, "#ffd75f"),
    }
    // Per-token accents for the segmented rows. The hex floors are the real
    // value here: not every theme ships feedback.success/error, and a colour
    // NAME in a dynamic `fg` is what crashed the host (see `col`).
    const ok = col(ctx?.theme?.text?.feedback?.success, "#5fd75f")
    const bad = col(ctx?.theme?.text?.feedback?.error, "#ff5f5f")
    const warn = col(ctx?.theme?.text?.feedback?.warning, th.warn)

    // Reactive view state. storage.memory is a reactive [store, update] pair:
    // clicking a row writes to it and the sidebar repaints. Without it the panel
    // still renders, just cannot expand rows.
    let view: Rec = { ...defaultSections(), sessionID: "", skills: 0, agents: 0, todos: 0, models: 0, waits: 0 }
    let setView: ((fn: (draft: Rec) => void) => void) | null = null
    try {
      const pair = ctx.storage?.memory?.(STATE, { initial: { ...defaultSections() } })
      if (pair?.[0] && typeof pair?.[1] === "function") {
        view = pair[0]
        setView = pair[1]
      }
    } catch (e) {
      log(`storage.memory unavailable (${short(e)}) — rows cannot expand`)
    }
    /**
     * Ask opencode to repaint. The rows below come from a plugin store and from
     * plain reads — neither is a host signal — so opencode has no reason to
     * repaint the sidebar for them. Measured on a real session: the store
     * updates landed (rev 0 -> 4, with the session id and skill count) while the
     * screen kept its first paint, i.e. an all-zero panel with a "⋯" marker that
     * never cleared. The host exposes the repaint hook its own views use, so ask
     * for one. Deferred through a timer on purpose: requesting a render from
     * inside the update a render is already applying is how a repaint becomes
     * re-entrant, and a re-entrant repaint is what a glitching screen looks like.
     */
    const repaint = () => {
      try {
        const r: any = ctx?.renderer
        const fn = r?.requestRender
        if (typeof fn === "function") {
          setTimeout(() => {
            try {
              fn.call(r)
            } catch {
              /* cosmetic: the panel still updates on the next host repaint */
            }
          }, 0)
        }
      } catch {
        /* no renderer on this version: the store still drives repaints */
      }
    }
    const patch = (fn: (draft: Rec) => void) => {
      try {
        setView?.(fn)
      } catch (e) {
        log(`state update failed: ${short(e)}`)
      }
      repaint()
    }
    /** Any number of rows can be open at once — `open` is a list of row ids. */
    const isOpen = (name: string) => (Array.isArray(view.open) ? view.open : []).includes(name)
    /**
     * Keep the animation running for a moment after an interaction. A click or
     * a fresh load wakes the frame tick for a few seconds, so the pulse is a
     * reaction the owner can see — not a permanent 2.4 fps repaint bill for a
     * panel nobody is looking at.
     */
    let animUntil = 0
    const wake = (ms = 4000) => {
      animUntil = Math.max(animUntil, Date.now() + Math.max(0, Number(ms) || 0))
    }
    /**
     * A row's icon colour: its accent, breathing to a dim blend while the row
     * is open. Read inside JSX (never the component body) so the frame counter
     * is a tracked dependency and the pulse actually repaints; a closed row
     * stays a steady accent.
     */
    const rowIconFg = (id: string, accent: string): string => {
      void view.frame
      if (!isOpen(id)) return accent
      return Number(view.frame ?? 0) % 2 ? mixHex(accent, "#000000", 0.5) : accent
    }

    // ---- the Next row's actions: reuse this panel's own mechanics, nothing new.
    // They live at setup scope so nextStep() (in the sidebar render) can hand one
    // to the row as a thunk; the ladder stays side-effect free — it BUILDS the
    // action, the row runs it on click.
    /** Open an existing section row by id (Next rules 2/4/5 expand it). */
    const openRow = (name: string) =>
      patch((d) => {
        const open = new Set<string>(Array.isArray(d.open) ? d.open : [])
        open.add(name)
        d.open = [...open]
      })
    /** Rule 1: a load error surfaced in-panel -> re-run the panel's own refresh
     *  command (the same one the `/harness-refresh` keybind already runs). */
    const retryScan = () => {
      try {
        ctx.keymap?.dispatch?.("harness.refresh")
      } catch (e) {
        log(`next retry failed: ${short(e)}`)
      }
    }
    /** Rule 3: window pressure. This plugin ships no compaction command, so name
     *  opencode's own via a toast — a hint, never a new sync/api. */
    const suggestCompact = () => {
      try {
        ctx.ui.toast?.show?.({ title: "harness", message: "run /compact to reclaim context", variant: "warning" })
      } catch {
        /* cosmetic */
      }
    }

    // Plain (non-reactive) detail rows: re-read on every load and shown as-is.
    const data: Rec = {
      tokens: null,
      cost: 0,
      // What the SUBAGENT sessions contributed to `tokens`/`cost` above — the
      // Tokens detail row prints it, so a family total stays traceable.
      subCount: 0,
      subTokens: 0,
      subCost: 0,
      // Children-only per-field breakdown of the same totals as subTokens —
      // null when host family discovery never ran or there are no children.
      subSplit: null as Rec | null,
      agent: "",
      model: "",
      contextLimit: 0,
      contextUsed: 0,
      steps: [] as Rec[],
      provsUsed: 0,
      // The last turn's tokens/sec for the Window header value (see
      // scanModels): "" when unmeasurable, so the header renders exactly as
      // before instead of noise.
      currentRate: "",
      // Output tokens of the last few assistant steps, oldest first: the
      // Tokens row draws one sparkline from it (see scanModels), so the shape
      // of the session is visible without a second read.
      spark: [] as number[],
      // When the last load landed. The header keeps a live dot for a couple
      // of seconds after it, so "the numbers just refreshed" is visible.
      loadedAt: 0,
      agents: [] as string[],
      // Agents that actually ran this session (selected + family children).
      agentsUsed: [] as string[],
      skills: [] as string[],
      // Skills this session loaded (see skill_uses in the server half).
      skillsUsed: [] as string[],
      facts: [] as string[],
      factsCount: 0,
      notesCount: 0,
      todos: [] as string[],
      todosDone: 0,
      todosFromProject: false,
      // The project's effective stage plan: detail lines plus the one-line
      // header value (stages + spawn budget). Read from `harness pipeline
      // --json`; see pipelinePlan().
      pipeline: [] as string[],
      pipelineValue: "",
      workers: [] as string[],
      workersActive: 0,
      waits: [] as string[],
      waitRows: [] as Rec[],
      waitSig: "",
      lastSkill: "",
      lastCompaction: "",
      lastRisk: "",
      files: [] as Rec[],
      vcsKnown: false,
      // Children left out past FAM_CAP (see familyIds): the Tokens detail
      // states the remainder, so a capped family never reads as a total.
      famHidden: 0,
      // Timestamp of the last COUNT(*) refresh in readProjectState — the
      // fast path holds the view's counts for POLL_MS (see load).
      countsAt: 0,
    }
    let sqlite: any = null
    let fs: any = null
    let sessionID = ""
    let loading = false
    let pendingFull = false
    /** Session whose message store has already been warmed once (see load). */
    let warmedFor = ""
    /** Family size from the last pass — a change means a subagent spawned or
     *  finished, and one extra pass is nudged (see load). One nudge pending. */
    let famSeen = 0
    let famTimer: any = null
    /** Last change-probe signature the fast path acted on (see probe). */
    let seenSig = ""
    /** Fast ticks since the last unconditional net pass. */
    let netTick = 0
    // Timestamp of the last slot render. This entrypoint is loaded in the
    // long-lived server process as well, where no slot ever renders — an
    // instance that polls forever with nobody watching is pure background
    // churn, so the poll below stands down when nothing has been drawn.
    let lastRender = 0

    // FEATURE 2 — "running stale code", computed ONCE at setup. opencode's
    // long-lived server/TUI can hold pre-restart code in memory while the
    // files on disk are already newer (doctor warns about file differences in
    // its OWN command; the panel never did). Compare this plugin file's mtime
    // to how long this process has been running: mtime newer than process
    // start means the loaded panel is older than disk. Guarded end to end — no
    // import.meta, a stat that throws, or a missing uptime all skip SILENTLY
    // (never a crash, never a repeated error), leaving the line unshown.
    let panelStale = false
    void (async () => {
      try {
        let self = ""
        try {
          const meta: any = import.meta
          self = String(meta?.path ?? (meta?.dir ? `${meta.dir}/tui.tsx` : ""))
        } catch {
          return // no import.meta on this host: silently skip
        }
        if (!self) return
        if (fs === null) fs = await import("node:fs") // the SAME dynamic import
        const st = fs.statSync(self)
        const startMs = Date.now() - (Number(process.uptime?.() ?? 0)) * 1000
        panelStale = isStaleFile(Number(st?.mtimeMs ?? 0), startMs)
      } catch {
        // stat throws / no uptime: silently skip — no line, no error spam
      }
    })()

    const location = () => {
      try {
        return ctx.location ?? ctx.data?.location?.default?.()
      } catch {
        return null
      }
    }
    /** The project root the panel reads; falls back to the process cwd. */
    const projectDir = (): string => {
      try {
        return String(location()?.directory ?? process.cwd?.() ?? ".")
      } catch {
        return "."
      }
    }
    /**
     * Open the folder where this section can be extended by hand. Skills open
     * the HOST's project dir (`.opencode/skills`): opencode discovers it on
     * its own and advertises every skill there, which is also where
     * `harness skills add` installs packs. The harness overlay
     * (`.opencode/harness/skills`) is still read first for a same-named skill,
     * but only this plugin registers it — a hand-added skill belongs where the
     * host itself looks. Agents live in `.opencode/agents`. Both are created on
     * demand, then
     * handed to the desktop opener — a terminal TUI cannot show a file manager
     * itself, and the toast always names the path when the opener is missing.
     */
    const openFolder = (kind: "skills" | "agents") => {
      const dir =
        kind === "skills"
          ? `${projectDir()}/.opencode/skills`
          : `${projectDir()}/.opencode/agents`
      void (async () => {
        try {
          if (fs === null) fs = await import("node:fs")
          fs.mkdirSync(dir, { recursive: true })
          if (typeof Bun === "undefined" || typeof Bun.spawn !== "function") {
            throw new Error("no process spawner on this host")
          }
          const proc = Bun.spawn(explorerCmd(dir), { stdout: "ignore", stderr: "ignore" })
          const code = await proc.exited
          if (Number(code ?? 0) !== 0) throw new Error(`opener exited ${code}`)
          ctx.ui.toast?.show?.({ title: "harness", message: `opened ${dir}`, variant: "info" })
        } catch (e) {
          try {
            ctx.ui.toast?.show?.({ title: "harness", message: `folder: ${dir} (${short(e)})`, variant: "warning" })
          } catch {
            /* cosmetic */
          }
        }
      })()
    }

    /** mtime+size of a state-DB file, "-" when it cannot be stat'ed. */
    const dbStamp = (path: string): string => {
      try {
        const st = fs?.statSync?.(path)
        return st ? `${st.mtimeMs}:${st.size}` : "-"
      } catch {
        return "-"
      }
    }
    /** Last project-DB stamp the probe saw, so it can report "the disk moved". */
    let dbSeen = ""

    /**
     * Change probe: a short signature of everything the panel shows, built from
     * O(1) LOCAL reads — no store sync, no SQLite open, no message walk, no
     * repaint. The fast tick compares it with the last one and does nothing at
     * all when they match, which is what makes an idle panel free instead of
     * "one full load every tick".
     *
     * What it fingerprints, and why that is enough:
     *   * message count + the LAST assistant row's id/output (scanned from the
     *     end, opencode's own header rule) — the Window/Models numbers move
     *     there, and a streaming step edits that same row in place;
     *   * this session's tokens/cost/model/agent + family size — the Tokens
     *     row, the footer chip and a subagent's arrival;
     *   * the state DB's mtime+size, file AND -wal (WAL writes land there), so
     *     a todo/worker/wait/fact write shows up without opening the DB.
     *
     * Deliberately NOT a full substitute for a load: it reads no row bodies, so
     * an edit to an OLDER assistant row (a retried step's cost) can slip past
     * it. That is what the 8s safety net below is for — this path only has to
     * be right about the common case, and the net reconciles the rest.
     */
    const probe = (): Rec => {
      const d = ctx.data
      const sig: string[] = [sessionID]
      let n = 0
      let last = ""
      try {
        const msgs = asArray(d?.session?.message?.list?.(sessionID))
        n = msgs.length
        // Index reads, never a spread/for-of: iterating here is the very walk
        // the gate exists to avoid.
        for (let i = n - 1; i >= 0; i--) {
          const m: Rec = msgs[i]
          if (String(m?.role ?? m?.type) !== "assistant") continue
          last = `${String(m?.id ?? "")}:${Number(m?.tokens?.output ?? 0) > 0 ? totalTokens(m.tokens) : 0}:${m?.summary ? 1 : 0}`
          break
        }
      } catch {
        /* store cold or drifted: the net still loads, the panel still settles */
      }
      sig.push(`${n}~${last}`)
      try {
        const s = d?.session?.get?.(sessionID) ?? null
        sig.push(`${totalTokens(s?.tokens)}:${Number(s?.cost ?? 0) || 0}:${modelId(s?.model)}:${String(s?.agent ?? "")}:${familyIds(d, sessionID).length}`)
      } catch {
        /* info row not loaded yet */
      }
      let db = false
      if (fs) {
        const dir = location()?.directory ?? process.cwd?.() ?? "."
        const path = stateDb(dir)
        const stamp = `${dbStamp(path)}/${dbStamp(`${path}-wal`)}`
        db = stamp !== dbSeen
        dbSeen = stamp
        sig.push(stamp)
      } else {
        // No fs yet (first pass): stay quiet rather than guess a change.
        sig.push("")
      }
      return { sig: sig.join("|"), db }
    }

    /**
     * Everything the panel reads off disk, in ONE read-only open of the project
     * state DB: the todo space, the worker pool, the wait countdowns and the
     * fact store.
     *
     * Todos: this session's list wins; with none, the newest list in the project
     * stands in, so the row shows the plan the project is following rather than a
     * dead "0 items". Workers: PROJECT-wide on purpose — the server half writes
     * a row when the `task` tool starts a worker, so a worker belongs to the
     * project, not to whichever opencode session asked for it.
     * Waits: PROJECT-wide like workers — a countdown belongs to the project, not
     * to the session that started it. `waitSig` is the STABLE identity (label +
     * deadline, not the ticking countdown) so a manual collapse sticks while the
     * same waits are pending, exactly like the todo signature below.
     *
     * Each query is guarded alone: a drifted schema costs that one section.
     */

    /**
     * Count values for the next state-DB open to reuse instead of scanning, or
     * null when it must scan. The fast path's DB opens — a todo tick, a worker
     * transition, a wait add each move the stamp — re-read the ROWS but not the
     * two full-table COUNT(*) scans below: those are held for POLL_MS on the
     * view (`countsAt`, written by load's patch), so one net pass pays for one
     * pair of scans instead of one scan per open. Module scope because the
     * project-state reader is module-level too; load is the only writer, and
     * the value is consumed on the next open (never carried across two).
     */
    let heldCounts: { facts: number; notes: number; workersActive: number } | null = null

    // FEATURE 1 — cached MEMORY.md lesson lines that shape the Next detail.
    // Read at most once per SLOW pass (see the slow gate in load), through the
    // SAME dynamic node:fs import the reader uses; null = never read, so the
    // render simply has no lesson. A miss (absent/unreadable file) is silent:
    // the catch keeps the cache as-is — no log, no thrown error, and because
    // the refresh rides the existing slow-window cadence (no new interval),
    // there is no tight retry loop either.
    let lessonsCache: string[] | null = null
    const refreshLessons = async (directory: string): Promise<void> => {
      try {
        if (fs === null) fs = await import("node:fs")
        const path = memoryPath(directory)
        if (!fs.existsSync(path)) {
          lessonsCache = [] // absent -> no lesson; the slow gate won't hammer it
          return
        }
        lessonsCache = lessonLines(fs.readFileSync(path, "utf8"))
      } catch {
        /* unreadable MEMORY.md: silently keep whatever the cache already held */
      }
    }

    const readProjectState = async (directory: string, sid: string) => {
      // Consumed once: load sets heldCounts right before the call when the
      // COUNT scans should be held (see the DB block in load), and the value
      // is read here before the first await.
      const held = heldCounts
      heldCounts = null
      const out = {
        todos: [] as string[],
        todosDone: 0,
        todosFallback: false,
        facts: [] as string[],
        factsCount: 0,
        notesCount: 0,
        workers: [] as string[],
        workersActive: 0,
        waits: [] as string[],
        waitRows: [] as Rec[],
        waitSig: "",
        lastSkill: "",
        lastCompaction: "",
        lastRisk: "",
        skillsUsed: [] as string[],
        files: [] as Rec[],
        vcsKnown: false,
      }
      try {
        if (fs === null) fs = await import("node:fs")
        if (sqlite === null) sqlite = await import("bun:sqlite")
        try {
          const uiPath = `${directory}/.opencode/harness/ui-state.json`
          const current = JSON.parse(fs.readFileSync(uiPath, "utf8"))
          if (current?.last_skill?.id) out.lastSkill = `${shortSkill(current.last_skill.id)}`
          if (current?.last_compaction?.chars) out.lastCompaction = `${current.last_compaction.chars} chars`
          // Human phrasing, not the raw verdict key: the row reads
          // "⚠ Risk elevated" and says out loud when a check asked first.
          if (current?.last_risk?.risk) {
            out.lastRisk = `${current.last_risk.risk}${current.last_risk.ask ? " · asks first" : ""}`
          }
        } catch {
          /* no UI state yet */
        }
        const dbPath = stateDb(directory)
        if (!fs.existsSync(dbPath)) return out
        const db = new sqlite.Database(dbPath, { readonly: true })
        try {
          try {
            const mine = db.query("SELECT text, status FROM todos WHERE session = ? ORDER BY id").all(sid) as Rec[]
            const rows = mine.length
              ? mine
              : (db.query("SELECT text, status FROM todos ORDER BY id DESC LIMIT ?").all(ROW_LIMIT) as Rec[]).reverse()
            // Say so when the list is the PROJECT's, not this session's: the
            // fallback is useful, but silently passing off another session's
            // plan as this one's is not.
            out.todosFallback = !mine.length && rows.length > 0
            out.todosDone = rows.filter((r) => String(r?.status ?? "") === "completed").length
            out.todos = rows.map((r) => `${todoMark(r?.status)} ${wcut(r?.text, 30)}`)
          } catch {
            /* no todos table yet */
          }
          try {
            if (held) {
              // Fast-path DB open: the two COUNT scans below are held on the
              // caller's view for POLL_MS (see load) — a DB stamp that moved
              // re-reads the rows, not the table walks. Same values, one
              // scan per net pass instead of one per open.
              out.workersActive = Number(held.workersActive ?? 0) || 0
            } else {
              // The active COUNT comes from SQL, not the window below: a long
              // worker can sit outside the newest rows while short ones finish.
              const active = db.query("SELECT count(*) AS n FROM workers WHERE status IN ('queued','running')").get() as Rec
              out.workersActive = Number(active?.n ?? 0) || 0
            }
            const rows = db
              .query("SELECT name, status, updated FROM workers ORDER BY rowid DESC LIMIT ?")
              .all(ROW_LIMIT) as Rec[]
            out.workers = rows.map((r) => {
              const status = String(r?.status ?? "?")
              // A retired row keeps its age (`! name · timeout 21m`): the flip
              // is visible as history, not a disappearance — while the active
              // count above already excludes it.
              const since = WORKER_LIVE.has(status) || status === "timeout" ? ` ${age(r?.updated)}` : ""
              return `${workerMark(status)} ${wcut(r?.name, 26).padEnd(26)} · ${status}${since}`
            })
          } catch {
            /* no workers table yet */
          }
          try {
            // The `wait` tool's countdown rows, soonest deadline first. Rows
            // past the deadline plus a small grace are hidden outright: the
            // record is removed on expiry, so anything still past-due here is
            // a killed wait whose delete never ran — it must never linger in
            // the panel (the sweep in the server half removes it on the next
            // touch of the table). The display ticks every second at render time
            // (see liveWaits) but the signature below does not, so a manual
            // collapse survives the countdown.
            // total_ms is new (the server half migrates old DBs best-effort):
            // read it when present, fall back to label+deadline when absent —
            // rows without totals keep the current text form (see waitTail).
            let wrows: Rec[]
            try {
              wrows = (
                db.query("SELECT label, deadline, total_ms AS total FROM waits ORDER BY deadline LIMIT ?").all(
                  ROW_LIMIT,
                ) as Rec[]
              ).filter((r) => Number(r?.deadline ?? 0) > Date.now() - WAIT_GRACE_MS)
            } catch {
              wrows = (
                db.query("SELECT label, deadline FROM waits ORDER BY deadline LIMIT ?").all(ROW_LIMIT) as Rec[]
              ).filter((r) => Number(r?.deadline ?? 0) > Date.now() - WAIT_GRACE_MS)
            }
            out.waitRows = wrows.map((r) => ({
              label: String(r?.label ?? ""),
              deadline: Number(r?.deadline ?? 0),
              total: Number((r as Rec)?.total ?? 0) || 0,
            }))
            out.waitSig = wrows.map((r) => `${String(r?.label ?? "")}~${Number(r?.deadline ?? 0)}`).join("\u0001")
            // Every row opens with the live mark, like the todo/worker marks
            // above: one icon in a stable column, never bare text. The tail
            // is the live countdown plus, when the row carries a total, its
            // elapsed/total bar — without one it is the old text (see waitTail).
            out.waits = wrows.map((r) => `◐ ${wcut(r?.label, 15)} · ${left(r?.deadline)}${waitTail(r)}`)
          } catch {
            /* no waits table yet */
          }
          try {
            if (held) {
              // Held counts (see the workers block above): same values,
              // no full-table scan on a fast-path open.
              out.factsCount = Number(held.facts ?? 0) || 0
              out.notesCount = Number(held.notes ?? 0) || 0
            } else {
              // One scan, two numbers: how much the store knows (facts) and how
              // much of it is turn activity (notes, tagged progress/done/blocked
              // by both writers). The Memory value says both — "11 facts · 70
              // notes" explains why the list shows four lines out of eighty-one.
              const fc = db.query(
                "SELECT count(*) AS n, " +
                  "coalesce(sum(text LIKE 'progress [%' OR text LIKE 'done [%' OR text LIKE 'blocked [%]'), 0) AS notes " +
                  "FROM facts",
              ).get() as Rec
              out.factsCount = Number(fc?.n ?? 0) || 0
              out.notesCount = Number(fc?.notes ?? 0) || 0
            }
            // A briefing, not a log: kind-labelled lines, newest of each kind
            // first (see digestFacts). The risk line above takes one of the
            // row's five slots, so the digest gives it up rather than pushing
            // the honest `… +N older` line out of view.
            out.facts = digestFacts(
              db.query("SELECT text, ts FROM facts ORDER BY id DESC LIMIT ?").all(FACT_SCAN) as Rec[],
              out.factsCount,
              out.lastRisk ? FACT_SLOTS - 1 : FACT_SLOTS,
            )
          } catch {
            /* no facts table yet */
          }
          try {
            // This session's loaded skills, newest first (written by the
            // server half's recordSkillUse). A DB from before usage tracking
            // simply has no table: that is "none used", not an error.
            out.skillsUsed = (
              db.query("SELECT name FROM skill_uses WHERE session = ? ORDER BY ts DESC LIMIT 20").all(sid) as Rec[]
            )
              .map((r) => String(r?.name ?? ""))
              .filter(Boolean)
          } catch {
            /* no skill_uses table yet */
          }
        } finally {
          db.close()
        }
      } catch {
        /* unreadable db */
      }
      return out
    }

    let scanned = false
    /**
     * When the slow half stops being re-attempted. A cold location store
     * answers empty on the first pass and fills when the server finishes
     * seeding it, so one empty pass must not latch `scanned` (see load) — but a
     * setup with genuinely no skills must still settle, so the re-attempts stop
     * at a wall-clock deadline.
     *
     * The budget is TIME, not a try count, and that is the whole fix: the
     * refresh is re-ticked at FAST_MS (500ms) with the 8s net pass still
     * unconditional, so a count of 5 was 1.7s of retrying where it used to be
     * ~40s. The latch therefore settled on the store while the seeding was
     * still in flight, and the panel froze at "0 skills" for the rest of the
     * session (live: "Skills 0 installed / (none seeded at this location)" with
     * skills on disk). 0 = no attempt yet: the window opens on the first one.
     */
    let slowUntil = 0
    /**
     * How many times a SETTLED latch has been re-opened because the section it
     * closed over was still empty (see load). The window expired on a miss
     * happens when seeding lands late, so one re-open must be possible — but
     * only LATE_REARMS, so a genuinely empty setup settles instead of
     * re-syncing on every pass. Reset with the latch on a session change.
     */
    let slowReopens = 0
    /**
     * Earliest time the next RETRY may run. A full pass (session change, first
     * load, `/harness-refresh`) ignores it — that is the caller's escape hatch.
     * Without a floor the window above would sync the location stores on every
     * 500ms tick that saw a change: 30s of budget at the tick rate instead of
     * the old 5 syncs per 40s.
     */
    let slowNext = 0
    /**
     * Verdict of the last slow pass: did all four store syncs beat the
     * time-box? Written by scanSlow itself (see below) — the outer settle()
     * around it maps ANY settlement to true, so its answer cannot gate the
     * latch: when a pass times out exactly on the time-box edge, the outer
     * race can resolve first and report success for a scan that failed.
     */
    let slowOk = false

    /**
     * The slow half of a scan: the lazily-synced location stores
     * (agents/skills/providers/models) and the context-window limit. A `sync()`
     * can block on the network and none of it changes between messages, so it
     * runs when the session changes, on the first load and on
     * `/harness-refresh` — plus, while the latch is down, on the retry floor
     * (see slowNext). The message walk that fills the Models rows is
     * deliberately NOT in here (see scanModels): it is a local read that has to
     * run every pass, because the message store only fills once its own sync
     * lands.
     *
     * Every sync is individually time-boxed: one unreachable provider registry
     * must not strand the whole panel on its placeholder.
     */
    const scanSlow = async (loc: any, data_: Rec): Promise<boolean> => {
      const store = data_?.location
      // Fresh verdict first (this prefix runs synchronously, so a pass that
      // never finishes still leaves slowOk false — see the declaration).
      slowOk = false

      // Location stores ARE lazy: they need sync first or list() is empty.
      // Each sync reports whether it beat the time-box: one unreachable
      // provider registry must not strand the whole panel on its
      // placeholder, and a pass whose syncs never landed must not latch
      // `scanned` either (see load).
      const synced = await Promise.all([
        settle(store?.model?.sync?.(loc), SCAN_MS),
        settle(store?.provider?.sync?.(loc), SCAN_MS),
        settle(store?.agent?.sync?.(loc), SCAN_MS),
        settle(store?.skill?.sync?.(loc), SCAN_MS),
      ])
      const provs = asArray(store?.provider?.list?.(loc))
      const models = asArray(store?.model?.list?.(loc))

      const [provId, modelName] = splitModel(data.model)
      const provEntry = provs.find((p: Rec) => String(p?.id ?? p?.name ?? "") === provId)
      const fromProvider =
        provEntry?.models?.[modelName] ??
        Object.values(provEntry?.models ?? {}).find((m: Rec) => String(m?.id ?? "").endsWith(modelName))
      const match = models.find((m: Rec) => {
        const id = String(m?.id ?? m?.name ?? "")
        return id === data.model || id === modelName || (modelName && id.endsWith(modelName))
      })
      const limit = fromProvider?.limit?.context ?? match?.limit?.context ?? match?.limits?.context
      data.contextLimit = Number(limit ?? 0) || 0

      data.agents = asArray(store?.agent?.list?.(loc))
        .map((a: Rec) => String(a?.name ?? a?.id ?? ""))
        .filter(Boolean)
        .filter((a: string) => !INTERNAL_AGENTS.has(a.toLowerCase()))
      data.skills = asArray(store?.skill?.list?.(loc))
        .map((s: Rec) => String(s?.id ?? s?.name ?? ""))
        .filter((s: string) => s.startsWith(HARNESS_PREFIX))
      // The verdict travels on slowOk, not the return: the outer settle()
      // maps even a `false` return to true (see load), so load must not read
      // this call's answer from the race.
      slowOk = synced.every(Boolean)
      return slowOk
    }

    /**
     * Models rows: assistant messages grouped by provider -> model, with the
     * step count and cost (the shape opencode's own sidebar uses). A plain
     * in-memory read, so it runs on EVERY load.
     *
     * Computing it only on the first load was the bug behind "Models never
     * populates": the message store starts empty, `message.sync()` fills it
     * afterwards, and the first pass had already frozen the rows at zero —
     * nothing recomputed them until a new session or a manual refresh.
     */
    const scanModels = (data_: Rec): void => {
      // THIS session's messages: the Window number below is one context window,
      // and a subagent's window has nothing to do with this session's.
      const mine = sessionID ? asArray(data_?.session?.message?.list?.(sessionID)) : []
      // Steps, though, count the whole family: a subagent's calls went through
      // models this session never touched, and leaving them out made the Models
      // rows disagree with the (now family-wide) Tokens total.
      const msgs = [...mine]
      for (const id of familyIds(data_, sessionID).slice(1)) {
        msgs.push(...asArray(data_?.session?.message?.list?.(id)))
      }
      // Context-window usage the way opencode's own header computes it: the LAST
      // assistant message with output wins, and a compaction summary counts its
      // output only. The session AGGREGATE keeps growing past the window, so
      // summing it pinned the bar at 100% for the rest of the session — that
      // was the wrong percentage, not a rounding slip.
      let ctxUsed = 0
      for (const m of mine) {
        if (String(m?.role ?? m?.type) !== "assistant") continue
        const t = m?.tokens
        if (!t || Number(t.output ?? 0) <= 0) continue
        ctxUsed = m?.summary ? Number(t.output ?? 0) : totalTokens(t)
      }
      data.contextUsed = ctxUsed
      const byProv = new Map<string, Map<string, { steps: number; cost: number }>>()
      for (const m of msgs) {
        if (String(m?.role ?? m?.type) !== "assistant") continue
        const prov = String(m?.providerID ?? m?.model?.providerID ?? "unknown")
        // Full model id, provider prefix stripped (the `prov:` header above
        // already says which provider): Row() left cell truncates the name
        // while the right stat never clips — no pre-truncation.
        const name = splitModel(modelId(m?.model) || data.model)[1] || "unknown"
        if (!byProv.has(prov)) byProv.set(prov, new Map())
        const inner = byProv.get(prov)!
        const cur = inner.get(name) ?? { steps: 0, cost: 0 }
        cur.steps += 1
        cur.cost += Number(m?.cost ?? 0)
        inner.set(name, cur)
      }

      // The last turn's tokens/sec travels in the Window header value, not
      // on a step row (see windowValue): a `· rate` suffix jammed name,
      // steps and rate together on narrow panels. This session only, like
      // the Window number itself — a subagent's window is not this one.
      // Only a real measurement is kept — turnRate's "" (unmeasurable)
      // collapses to no prefix at all.
      const measured = turnRate(lastTurn(mine))
      data.currentRate = /^\d[\d,]* tok\/s$/.test(measured) ? measured : ""
      data.agentsUsed = usedAgents(data_, sessionID)

      // Sparkline series: this session's output tokens per assistant step,
      // oldest first, capped at the row's width. Already-walked messages, so
      // no extra read; a session with no steps yields an empty series and the
      // Tokens row simply omits the line.
      const series: number[] = []
      for (const m of mine) {
        if (String(m?.role ?? m?.type) !== "assistant") continue
        const out = Number(m?.tokens?.output ?? 0)
        if (out > 0) series.push(out)
      }
      data.spark = series.slice(-10)

      const steps: Rec[] = []
      for (const [prov, used] of byProv) {
        // A provider line WITHOUT catalog counts: "kilo · 392 models" is
        // inventory trivia — what matters is what this session routed through
        // it, and the available-count lived on a shape that drifts (a
        // Provider.Info row carries no `models` map on 2.0.14).
        steps.push({ row: `${cut(prov, 20)}:`, kind: "provider" })
        for (const [name, e] of used) {
          // Justified inside the detail budget: model left, steps right via
          // space-between, with a `·` separator so the name can never glue
          // to the count. The full model id rides along — Row() left cell
          // truncates the name, the right stat never clips.
          // Per-model cost stays out — the Tokens row owns `$`.
          const row = `${name} · ${e.steps} step${e.steps === 1 ? "" : "s"}`
          steps.push({ row, kind: "row" })
        }
      }
      // Nothing sent yet: the selected model is still the model in use — a
      // "fallback" row that is deliberately NOT counted as usage ("1 used"
      // before the first message was the old lie).
      if (!steps.length && data.model) {
        steps.push({ row: `${data.model} · selected`, kind: "fallback" })
      }
      data.steps = steps
      data.provsUsed = byProv.size
    }

    /**
     * Waits detail lines recomputed at RENDER time from the stored deadlines,
     * so the 1s tick below (a bare `rev` bump) shows a live countdown with no
     * DB read. Same shape as the load-time rows in readProjectState — those
     * stay the count source and the no-row fallback (waitRows is always set
     * alongside them, but a drifted shape must still render something).
     */
    const liveWaits = (): string[] => {
      const rows = Array.isArray(data.waitRows) ? data.waitRows : null
      if (!rows) return data.waits
      return rows
        .filter((r: Rec) => Number(r?.deadline ?? 0) > Date.now() - WAIT_GRACE_MS)
        .map((r: Rec) => `◐ ${wcut(r?.label, 15)} · ${left(r?.deadline)}${waitTail(r)}`)
    }

    /**
     * One pass over every source. `full` re-runs the slow location stores; the
     * fast path (see the probe) passes `{sync:false, db}` instead, because the
     * message store is already live from opencode's own event stream and the
     * state DB was just stat'ed — re-syncing and re-opening it there would
     * multiply the two heaviest steps by the tick rate for nothing.
     *
     * Resolves true when a pass actually ran. The fast path uses that to hold
     * its fingerprint back until the pass is accepted, so a change seen while
     * another pass was in flight is retried on the next tick, never swallowed.
     */
    const load = async (full = false, opts: Rec = {}): Promise<boolean> => {
      // A `full` request must never be dropped on the floor: the session id
      // arrives with the first slot render, i.e. while the setup-time load is
      // usually still in flight, and losing that one left the panel showing a
      // session-less, all-zero snapshot forever. Queue it instead.
      if (loading) {
        pendingFull = pendingFull || full
        return false
      }
      loading = true
      // "scanning…" is driven by a REACTIVE flag, never by the plain `loading`
      // guard: read inside a tracked JSX expression (where it is not reactive),
      // a plain variable reports whatever it happened to hold at that repaint.
      // It is cleared in the same state update that bumps `rev`, and the scan is
      // time-boxed, so the marker can never outlive its scan.
      patch((d) => {
        d.scanning = true
      })
      const notes: string[] = []
      try {
        const loc = location()
        const directory: string = loc?.directory ?? process.cwd?.() ?? "."
        const data_ = ctx.data

        // Read the session FIRST. `session.sync()` invalidates the store and
        // re-populates it asynchronously, so `get()` on the same tick after a
        // sync returns nothing — that silently produced an empty panel. The
        // syncs are therefore only kicked off at the end, to warm the store for
        // the next poll.
        const session = sessionID ? data_?.session?.get?.(sessionID) ?? null : null
        data.agent = String(session?.agent ?? "")
        data.model = modelId(session?.model)
        // Usage = THIS session plus every subagent it spawned. `session.get`
        // returns one row and each `task` child is its own session with its own
        // tokens, so summing the family is what makes the Tokens row, the footer
        // chip and the Models totals account for the workers at all.
        let merged: Rec | null = null
        let subCount = 0
        let subTokens = 0
        let subCost = 0
        let subInput = 0
        let subOutput = 0
        let subReasoning = 0
        let subCache = 0
        const fam = familyScan(data_, sessionID)
        data.famHidden = fam.hidden
        for (const id of fam.ids) {
          const s = id === sessionID ? session : data_?.session?.get?.(id) ?? null
          const t = s?.tokens ?? null
          if (!t) continue
          if (!merged) merged = { input: 0, output: 0, reasoning: 0, cache: { read: 0, write: 0 } }
          merged.input += Number(t.input ?? 0) || 0
          merged.output += Number(t.output ?? 0) || 0
          merged.reasoning += Number(t.reasoning ?? 0) || 0
          merged.cache.read += Number(t.cache?.read ?? 0) || 0
          merged.cache.write += Number(t.cache?.write ?? 0) || 0
          if (id !== sessionID) {
            subCount += 1
            subTokens += totalTokens(t)
            subCost += Number(s?.cost ?? 0) || 0
            subInput += Number(t.input ?? 0) || 0
            subOutput += Number(t.output ?? 0) || 0
            subReasoning += Number(t.reasoning ?? 0) || 0
            subCache += (Number(t.cache?.read ?? 0) || 0) + (Number(t.cache?.write ?? 0) || 0)
          }
        }
        data.tokens = merged
        data.subCount = subCount
        data.subTokens = subTokens
        data.subCost = subCost
        // The per-field split of the SAME child set subTokens totals — shown
        // in the Tokens row so the family total is traceable, never re-summed.
        data.subSplit = subCount > 0 ? { input: subInput, output: subOutput, reasoning: subReasoning, cache: subCache } : null
        // opencode's own cost accessor: it sums the family for a root row, so
        // the children are already inside it once discovery lands. The fallback
        // hand-sums this row plus the subagents for when that accessor drifts.
        try {
          const c = Number(sessionID ? data_?.session?.cost?.(sessionID) : NaN)
          data.cost = Number.isFinite(c) && c > 0 ? c : Number(session?.cost ?? 0) + subCost
        } catch {
          data.cost = Number(session?.cost ?? 0) + subCost
        }

        // What the section reads BEFORE this pass decides anything: the latch
        // must be judged against the section as it stands, not against what the
        // window that set it happened to see.
        const stillEmpty = data.skills.length === 0 && data.agents.length === 0
        // Slow sources only when they can have changed: session change, first
        // load, or an explicit refresh (see scanSlow). An unlatched panel
        // re-enters on a floor, so a cold first pass keeps getting chances —
        // a `full` pass never waits for the floor.
        if (full || (!scanned && Date.now() >= slowNext)) {
          slowNext = Date.now() + SLOW_RETRY_MS
          // FEATURE 1: refresh the Next-step lesson cache on the SAME slow
          // gate — at most once per slow pass, riding the window above, so it
          // needs no new interval and cannot become a retry loop.
          void refreshLessons(directory)
          // The outer time-box is a hang-guard only — its answer is ignored
          // on purpose (see slowOk): it reports true for any settlement,
          // including a pass that timed out exactly on the edge.
          await settle(scanSlow(loc, data_), SCAN_MS)
          // A cold store answers empty on the first pass and fills when the
          // server finishes seeding it, so latching on that first pass froze
          // the panel at "0 skills" forever. Latch only on a pass whose syncs
          // landed AND showed something; the window (slowUntil) is the exit
          // for a setup with genuinely no skills, so it settles instead of
          // syncing forever — and it is what stops the re-attempts, not a try
          // count, which the 500ms tick turned into 1.7s of retrying. ALL slow
          // outputs must read non-empty before the early latch: pass 1 can see
          // agents (local builtins, instant) while the server-side skill
          // seeding has not landed yet, and latching on that one warm store
          // froze Skills at 0 until a manual refresh re-ran the slow half.
          if (slowUntil === 0) slowUntil = Date.now() + SLOW_WINDOW_MS
          const populated = data.skills.length > 0 && data.agents.length > 0
          if ((slowOk && populated) || Date.now() >= slowUntil) scanned = true
        } else if (scanned && stillEmpty && slowReopens < LATE_REARMS) {
          // A settled latch is recoverable in-session. The window can expire on
          // a section that was still seeding — the location stores fill lazily,
          // so skills can land AFTER the deadline — and latching that emptiness
          // left the section invisible until a manual `/harness-refresh`
          // (live: "Skills 0 installed" with skills on disk). Re-open the
          // window ONCE: the budget is LATE_REARMS per session change, never a
          // loop, so a genuinely skill-free setup still settles. The pass this
          // re-arms is the same time-boxed slow half — no extra host call.
          slowReopens += 1
          scanned = false
          slowUntil = Date.now() + SLOW_WINDOW_MS
          slowNext = 0
        }
        // Cheap, and only correct AFTER the message store has filled — so it
        // runs on every pass, not on the slow half.
        scanModels(data_)

        // One read-only open of the project state DB for the todo space, the
        // worker pool and the fact store (all local, and they work before the
        // first message because they are keyed by directory/session, not by the
        // message store). Skipped by the fast path when the DB has not moved:
        // the rows just read are still the truth, and the open is the single
        // most expensive step in a pass.
        if (opts.db !== false) {
          // The two full-table COUNT(*) scans inside are the only O(rows)
          // reads in the open, and the open can be triggered by ANY pass:
          // every todo tick, worker transition or wait add moves the DB stamp
          // and pulls the fast path into one. The values move slowly, so hold
          // them on the view with a timestamp and refresh only when POLL_MS
          // (the 8s net pass) has passed — same numbers, one scan per net
          // pass instead of one per open. A `full` pass (session change,
          // first load, refresh) always re-scans.
          const hold = !full && Number(view.countsAt ?? 0) > 0 && Date.now() - Number(view.countsAt) < POLL_MS
          heldCounts = hold
            ? { facts: data.factsCount, notes: data.notesCount, workersActive: data.workersActive }
            : null
          const state = await readProjectState(directory, sessionID)
          data.countsAt = hold ? data.countsAt : Date.now()
          data.todos = state.todos
          data.todosDone = state.todosDone
          data.todosFromProject = state.todosFallback
          data.facts = state.facts
          data.factsCount = state.factsCount
          data.notesCount = state.notesCount
          data.workers = state.workers
          data.workersActive = state.workersActive
          data.waits = state.waits
          data.waitRows = state.waitRows
          data.waitSig = state.waitSig
          data.lastSkill = state.lastSkill
          data.lastCompaction = state.lastCompaction
          data.lastRisk = state.lastRisk
          data.skillsUsed = state.skillsUsed
        }
        // The stage plan is data, not a prompt constant (harness/pipeline.py):
        // Python owns the defaults and the project layer, and this row shows
        // exactly the document the orchestrator reads at task start. Cached by
        // config mtime, so a normal poll costs a couple of stat() calls.
        try {
          const plan = await pipelinePlan(directory)
          data.pipeline = plan.lines
          data.pipelineValue = plan.value
        } catch {
          data.pipeline = ["pipeline unavailable — `harness pipeline` did not answer"]
          data.pipelineValue = "unavailable"
        }
        if (typeof ctx?.vcs?.status === "function") {
          data.vcsKnown = true
          try {
            let rows: Rec[] | null = null
            const done = await settle((async () => {
              rows = await ctx.vcs.status()
            })(), SCAN_MS)
            data.files = done && Array.isArray(rows)
              ? rows.map((r: Rec) => ({
                  file: String(r?.file ?? ""),
                  status: String(r?.status ?? "?"),
                  additions: Number(r?.additions ?? 0) || 0,
                  deletions: Number(r?.deletions ?? 0) || 0,
                }))
              : []
          } catch {
            data.files = []
          }
        } else {
          // Host without ctx.vcs.status: ask git directly (git status --porcelain=v1
          // and git diff --numstat HEAD). Same row shape as the host API so the
          // render path is unchanged; untracked rows have no numstat line,
          // so they report +0/-0.
          try {
            let rows: Rec[] | null = null
            const done = await settle((async () => {
              const run = async (cmd: string[]): Promise<{ ok: boolean; text: string }> => {
                try {
                  const proc = Bun.spawn(cmd, { stdout: "pipe", stderr: "ignore" })
                  const [out, code] = await Promise.all([new Response(proc.stdout).text(), proc.exited])
                  return { ok: code === 0, text: out ?? "" }
                } catch {
                  return { ok: false, text: "" }
                }
              }
              const st = await run(["git", "-C", directory, "status", "--porcelain=v1"])
              const ns = await run(["git", "-C", directory, "diff", "--numstat", "HEAD"])
              if (!st.ok || !ns.ok) return
              const adds = new Map<string, { additions: number; deletions: number }>()
              for (const line of ns.text.split("\n")) {
                const parts = line.split("\t")
                if (parts.length >= 3) adds.set(parts[2], { additions: Number(parts[0]) || 0, deletions: Number(parts[1]) || 0 })
              }
              const merged: Rec[] = []
              for (const line of st.text.split("\n")) {
                if (line.length < 4) continue
                const path = line.slice(3)
                const a = adds.get(path)
                merged.push({ file: path, status: line.slice(0, 2).trim() || "?", additions: a?.additions ?? 0, deletions: a?.deletions ?? 0 })
              }
              rows = merged
            })(), SCAN_MS)
            if (done && rows !== null) {
              data.vcsKnown = true
              data.files = rows
            }
          } catch {
            // git missing or no Bun global: degrade exactly as before —
            // vcsKnown stays false and the row renders unavailable.
          }
        }

        // warm the session store for the next poll (see the note above on why
        // this cannot happen before the reads)
        if (sessionID) {
          // {children:true}: fetch this session AND its subagent sessions in one
          // round trip — a `task` child is a separate Session.Info with its own
          // tokens, and until discovery lands, the Tokens row, the chip's $/tok
          // and opencode's own `session.cost` all miss what the workers spent.
          // Network round trips: the fast path leaves them to the net poll,
          // because the message store is already live off the event stream.
          if (opts.sync !== false) {
            void settle(data_?.session?.sync?.(sessionID, { children: true }), SCAN_MS)
            void settle(data_?.session?.message?.sync?.(sessionID), SCAN_MS)
            // subagent messages feed the Models rows too (see scanModels)
            for (const id of familyIds(data_, sessionID).slice(1)) {
              void settle(data_?.session?.message?.sync?.(id), SCAN_MS)
            }
          }
          // The message store fills asynchronously, so this session's model rows
          // land on the NEXT pass. Nudge one so they appear with the session
          // instead of up to POLL_MS later (once per session — a self-scheduling
          // loop here would be a load storm).
          if (warmedFor !== sessionID) {
            warmedFor = sessionID
            setTimeout(() => void load(), 500)
          }
          // A changed family size means a subagent spawned or finished: nudge
          // ONE more pass so its usage lands in ~0.5s instead of a full poll.
          // The size is read from discovery's result, so the follow-up passes
          // see the new member and then stop: bounded at two nudges per spawn.
          const famCount = familyIds(data_, sessionID).length
          if (famCount !== famSeen) {
            famSeen = famCount
            if (famTimer === null) {
              famTimer = setTimeout(() => {
                famTimer = null
                void load()
              }, 500)
            }
          }
        }
      } catch (e) {
        notes.push(short(e))
      } finally {
        // A load just landed: the header's live dot and the icon pulse should
        // show it for a moment instead of the numbers mutating silently.
        data.loadedAt = Date.now()
        patch((d) => {
          d.sessionID = sessionID
          d.skills = data.skills.length
          d.agents = data.agents.length
          d.todos = data.todos.length
          d.todosDone = data.todosDone
          d.todosProject = data.todosFromProject
          d.workersActive = data.workersActive
          d.workers = data.workers.length
          d.waits = data.waits.length
          d.models = data.steps.filter((s: Rec) => s.kind === "row").length
          // Providers the session actually ROUTED through: the store-wide
          // count ("6 providers" installed, 3 used) read as wrong data.
          d.providers = data.provsUsed
          // facts never reached the view state before this — header and Memory
          // printed 0 even with facts on disk.
          d.facts = data.factsCount
          // How many of those are turn activity rather than knowledge: the
          // Memory value splits the two instead of calling every note a fact.
          d.notes = data.notesCount
          // When the COUNT scans last ran (see the DB block above): the
          // timestamp is the fast path's hold gate, so it travels with the
          // values it guards.
          d.countsAt = data.countsAt
          // Whether the slow location stores have settled: the Skills rows
          // read it to print "syncing…" while cold instead of the settled
          // "none seeded" line.
          d.scanned = scanned
          // Todos do NOT auto-expand. opencode ships its own todo UI now, and
          // two lists opening at once is noise: this row stays a count unless
          // the user opens it (the waits row still opens itself — it is a
          // countdown, not a second copy of the host's plan).
          d.todoSig = data.todos.join("\u0000")
          // A wait that appears or changes opens its own row while anything
          // is pending; when none is, the row leaves `open` so the footer
          // count stays honest (the row itself hides on `waits`, below).
          const waitSig = String(data.waitSig ?? "")
          if (waitSig !== (d.waitSig ?? "")) {
            d.waitSig = waitSig
            const open = new Set<string>(Array.isArray(d.open) ? d.open : [])
            if (waitSig) open.add("waits")
            else open.delete("waits")
            d.open = [...open]
          }
          // Surface a load failure in the panel itself: cli-side console.error
          // does not reach opencode's log, so a silent catch would leave only
          // an empty-looking panel to debug.
          d.note = notes[0] ?? ""
          d.scanning = false
          // The rows above are plain objects, not reactive: bump a counter the
          // render reads so the store notifies and the panel repaints with the
          // freshly loaded stats.
          d.rev = Number(d.rev ?? 0) + 1
        })
        // Reconcile the 1s Waits tick with the rows just read: it starts when
        // a wait is pending and stops (with one cheap reconciling pass) when
        // none is — never a dangling timer past the last deadline.
        ensureWaitTick()
        wake(2400)
        loading = false
        if (pendingFull) {
          pendingFull = false
          void load(true)
        }
        return true
      }
    }

    const noteSession = (sid: unknown) => {
      const next = String(sid ?? "")
      if (!next || next === sessionID) return
      sessionID = next
      // A new session can mean a new project directory with cold stores
      // again: the slow half must re-prove itself, not inherit the latch.
      scanned = false
      slowUntil = 0
      slowNext = 0
      // the re-open budget belongs to the same session change as the latch
      slowReopens = 0
      // The new session's numbers differ from the fingerprint by construction,
      // so the fast path must not treat its first pass as a repeat of the old
      // session's.
      seenSig = ""
      void load(true) // a new session invalidates every slow source
    }

    /** Every slot render goes through here: it marks the panel as on-screen. */
    const rendered = (props: Rec) => {
      lastRender = Date.now()
      noteSession(props?.sessionID)
    }

    void load(true) // first load runs once a session id arrives from the slot
    let timer: any = null
    try {
      // ONE interval, two jobs. The fast path runs the change probe first and
      // does nothing at all when nothing moved, so a turn's end shows up within
      // a tick instead of up to POLL_MS later; every NET_EVERY-th tick is the
      // unconditional pass, unchanged: it re-proves a cold location store,
      // refreshes the time-derived rows (worker ages), reconciles anything the
      // probe cannot see and re-syncs the message store. Same stand-down as
      // before, same single timer, released in the cleanup below.
      timer = setInterval(() => {
        if (lastRender === 0 || Date.now() - lastRender > POLL_MS * 4) return
        netTick += 1
        if (netTick % NET_EVERY !== 0) {
          let p: Rec | null = null
          try {
            p = probe()
          } catch {
            p = null
          }
          // No signature (probe drifted) or no change: no walk, no DB, no
          // repaint — the idle cost is the probe itself and nothing else.
          if (!p?.sig || p.sig === seenSig) return
          // Hold the new signature back until the pass is actually accepted:
          // a change seen mid-pass is retried next tick, never swallowed.
          void load(false, { sync: false, db: p.db })
            .then((ran) => {
              if (ran) seenSig = p!.sig
            })
            .catch((e) => log(`fast pass failed: ${short(e)}`))
          return
        }
        void load()
      }, FAST_MS)
    } catch (e) {
      log(`poll unavailable: ${short(e)}`)
    }

    /**
     * Is a frame worth drawing right now? Only while someone is looking at
     * something that moves: a row is open, a read is in flight, a worker or a
     * wait is live, or a click/load just woke the panel. A collapsed idle
     * panel stays byte-identical between polls — the animation is a reaction,
     * never a background bill. Same off-screen stand-down as the poll.
     */
    const animating = (): boolean => {
      if (lastRender === 0 || Date.now() - lastRender > POLL_MS * 4) return false
      if (Array.isArray(view.open) && view.open.length) return true
      if (view.scanning) return true
      if (Date.now() < animUntil) return true
      if (Number(view.workersActive ?? 0) > 0) return true
      if (Number(view.waits ?? 0) > 0) return true
      return false
    }
    let animTimer: any = null
    try {
      // The frame is a store counter, so the same reactive path that already
      // repaints the panel carries the animation — no direct render call, no
      // second renderer hook.
      animTimer = setInterval(() => {
        if (!animating()) return
        patch((d) => {
          d.frame = Number(d.frame ?? 0) + 1
        })
      }, ANIM_MS)
    } catch (e) {
      log(`animation tick unavailable: ${short(e)}`)
    }

    // The Waits countdown ticks between host repaints: the poll above is what
    // refreshes the rows, so a `28s left` label sat stale until the next pass.
    // This 1s timer only bumps `rev` — the Waits detail lines recompute
    // left() from the stored deadlines on every render (see liveWaits), so a
    // bump is a fresh countdown with no DB read. It runs only while an
    // unexpired wait exists and clears itself when none remains; like the
    // poll it stands down when the panel is off-screen, and it is released
    // with the plugin (see the cleanup below). setInterval is the same
    // primitive the poll above already relies on in this host.
    let tickTimer: any = null
    const waitAlive = (): boolean =>
      (Array.isArray(data.waitRows) ? data.waitRows : []).some(
        (r: Rec) => Number(r?.deadline ?? 0) > Date.now() - WAIT_GRACE_MS,
      )
    const stopWaitTick = () => {
      if (tickTimer !== null) {
        try {
          clearInterval(tickTimer)
        } catch {
          /* already released */
        }
        tickTimer = null
      }
    }
    const ensureWaitTick = () => {
      if (!waitAlive()) {
        // Rows just drained: one cheap pass reconciles the count and leaves
        // `open`, instead of waiting up to POLL_MS with a stale row on screen.
        if (tickTimer !== null) {
          stopWaitTick()
          void load()
        }
        return
      }
      if (tickTimer !== null) return
      try {
        tickTimer = setInterval(() => {
          if (!waitAlive()) {
            stopWaitTick()
            void load()
            return
          }
          if (lastRender === 0 || Date.now() - lastRender > POLL_MS * 4) return
          patch((d) => {
            d.rev = Number(d.rev ?? 0) + 1
          })
        }, 1000)
      } catch (e) {
        log(`wait tick unavailable: ${short(e)}`)
      }
    }

    const toggleSidebar = () => {
      try {
        ctx.keymap?.dispatch?.("session.sidebar.toggle")
      } catch (e) {
        log(`sidebar toggle failed: ${short(e)}`)
      }
    }

    // ---- commands: registered inside a slot (keymap needs the Provider) --
    try {
      ctx.ui.slot({
        append: "app",
        render: (props: Rec) => {
          rendered(props)
          try {
            ctx.keymap?.layer?.(() => ({
              mode: "global",
              priority: 20,
              commands: [
                {
                  id: "harness.sidebar",
                  title: "Harness: toggle stats sidebar",
                  group: "Harness",
                  bind: "ctrl+g",
                  palette: true,
                  slash: { name: "harness", aliases: ["hp"] },
                  run: toggleSidebar,
                },
                {
                  id: "harness.refresh",
                  title: "Harness: refresh stats",
                  group: "Harness",
                  palette: true,
                  slash: { name: "harness-refresh", aliases: ["hr"] },
                  run: async () => {
                    await load(true) // the refresh command re-scans everything
                    try {
                      ctx.ui.toast?.show?.({
                        title: "harness",
                        message: headline(),
                        variant: view.note ? "warning" : "info",
                      })
                    } catch {
                      /* cosmetic */
                    }
                  },
                },
              ],
              bindings: ["harness.sidebar", "harness.refresh"],
            }))
          } catch (e) {
            log(`keymap layer failed: ${short(e)}`)
          }
          return null
        },
      })
    } catch (e) {
      log(`app slot failed: ${short(e)}`)
    }

    // A plugin slot must never take down the host sidebar: log the failing
    // thunk once (the key names it, so the underlying read still gets fixed)
    // and hand the host the fallback — never undefined, even on repaint.
    const safeCall = <T,>(where: string, fn: () => T, fallback: T): T => {
      try {
        return fn()
      } catch (e) {
        if (!loggedFailures.has(where)) {
          loggedFailures.add(where)
          log(`${where} failed: ${short(e)}`)
        }
        return fallback
      }
    }

    /**
     * One stat row in the Kilo section grammar: a header of chevron + bold
     * title (text colour) + spacer pinning the muted value right, and
     * justified detail rows (label left, value right, both muted) full-bleed
     * from the left edge (paddingLeft 0) — split at the separators the data
     * already uses. Colour lives only in status dots and +/- diffs (via
     * tone/lineParts); every other line renders muted.
     *
     * `lines()` is called INSIDE the JSX expression on purpose: Solid re-runs
     * tracked JSX expressions, not the component/render body, so a plain
     * `const rows = lines()` up here would freeze at the first paint and keep
     * showing the pre-load snapshot no matter what the store did later.
     */
    const Row = (props: {
      id: string
      /** One-cell glyph: colour carries the section, the glyph carries its kind. */
      icon: string
      /** Hex accent for the icon, the chevron and the default value. */
      accent: string
      label: string
      value: () => string
      lines: () => string[]
      empty: string
      /** No data yet: render the row muted instead of dropping it (see quiet below). */
      hide?: () => boolean
      /** Optional value colour — the Window row tints itself by pressure. */
      valueFg?: () => string
      /**
       * Optional detail-row colour per line (strings unchanged — colour only):
       * active items pop in the stronger colour, settled ones recede to muted.
       */
      tone?: (line: string) => string
      /**
       * Optional per-token colours for detail lines: when present it wins for
       * that row and `tone` is skipped. Strings unchanged — colour only.
       */
      lineParts?: (line: string) => Array<{ text: string; fg: string }>
      /**
       * Optional per-token colours for the header value: when present it wins
       * and `valueFg` is skipped. Strings unchanged — colour only.
       */
      valueParts?: () => Array<{ text: string; fg: string }>
      /**
       * Run this instead of the open-toggle when a row is not a plain
       * expander: the actionable Next row fires its chosen step here (expand
       * a sibling / re-run refresh / hint compaction). Same per-row click
       * pattern, so it shares the patch/repaint path its siblings use.
       */
      onActivate?: () => void
      /**
       * Optional "open the source folder" chip at the end of the header. It
       * sits OUTSIDE the clickable header box, so pressing it never toggles
       * the row — a separate hit target, same reason the sidebar is clickable
       * at all.
       */
      action?: () => void
    }) => {
      // Empty sections stay visible but muted, so a missing section never
      // reads as a broken plugin: the row keeps its place and stays
      // clickable, and expanding it shows the "nothing here yet" detail
      // (props.empty). Only the colours go quiet.
      const quiet = safeCall(`row:${props.id}.hide`, () => props.hide?.() ?? false, false)
      return (
      <box flexDirection="column">
        <box flexDirection="row" minWidth={0}>
        <box
          flexDirection="row"
          flexGrow={1}
          gap={1}
          minWidth={0}
          onMouseDown={() =>
            safeCall(`row:${props.id}.click`, () => {
              wake(4000)
              if (props.onActivate) props.onActivate()
              else
                patch((d) => {
                  const open = new Set<string>(Array.isArray(d.open) ? d.open : [])
                  if (open.has(props.id)) open.delete(props.id)
                  else open.add(props.id)
                  d.open = [...open]
                })
              return true
            }, false)
          }
        >
          <text fg={isOpen(props.id) ? props.accent : th.muted} flexShrink={0} wrapMode="none">
            {isOpen(props.id) ? "▾" : "▸"}
          </text>
          <text fg={quiet ? th.muted : rowIconFg(props.id, props.accent)} flexShrink={0} wrapMode="none">
            {props.icon}
          </text>
          <text fg={quiet ? th.muted : th.base} bold flexShrink={0} wrapMode="none" truncate>
            {props.label}
          </text>
          <text flexGrow={1} wrapMode="none" truncate>
            {" "}
          </text>
          {(() => {
            const parts = props.valueParts
              ? safeCall(`row:${props.id}.valueParts`, () => props.valueParts?.() ?? null, null)
              : null
            if (Array.isArray(parts)) {
              return parts.map((p) => (
                <text fg={quiet ? th.muted : (p.fg ?? th.muted)} flexShrink={0} wrapMode="none">
                  {String(p.text ?? "")}
                </text>
              ))
            }
            const vfg = quiet
              ? th.muted
              : safeCall(`row:${props.id}.valueFg`, () => props.valueFg?.() ?? props.accent, props.accent)
            return (
              <text fg={vfg} flexShrink={0} wrapMode="none">
                {String(safeCall(`row:${props.id}.value`, props.value, "") ?? "")}
              </text>
            )
          })()}
        </box>
        {props.action ? (
          <text
            fg={props.accent}
            flexShrink={0}
            wrapMode="none"
            onMouseDown={() =>
              safeCall(`row:${props.id}.action`, () => {
                wake(2000)
                props.action?.()
                return true
              }, false)
            }
          >
            {" ↗"}
          </text>
        ) : null}
        </box>
        {isOpen(props.id) ? (
          <box flexDirection="column" paddingLeft={0}>
            {(() => {
              const got = safeCall(`row:${props.id}.lines`, props.lines, [] as string[])
              const all = Array.isArray(got) ? got.map((l) => String(l ?? "")) : []
              const rows: string[] = all.length ? all.slice(0, DETAIL_LIMIT) : [props.empty]
              // A count that outgrows its list ("11 available", 5 shown) is
              // the dishonesty users notice — always say how many more exist.
              if (all.length > DETAIL_LIMIT) rows.push(`… +${all.length - DETAIL_LIMIT} more`)
              return rows.map((l) => {
                const raw = props.lineParts
                  ? safeCall(`row:${props.id}.lineParts`, () => props.lineParts?.(l) ?? null, null)
                  : null
                const parts = Array.isArray(raw) ? raw.map((p) => ({ text: String(p?.text ?? ""), fg: p?.fg ?? th.muted })) : null
                return Array.isArray(parts) ? (() => {
                  // Justified dot/status rows: label left, value right,
                  // full-bleed from column 0. The dot keeps its colour left;
                  // the trailing value (after " · ") pins right. No " · " —
                  // full-width left line, the justified-with-no-value form.
                  const joined = parts.map((p) => p.text).join("")
                  const sep = joined.indexOf(" · ")
                  if (sep < 0) {
                    return (
                      <box flexDirection="row" justifyContent="space-between" minWidth={0}>
                        <box flexDirection="row" flexGrow={1} minWidth={0}>
                          {parts.map((p, idx) => (
                            <text fg={p.fg} wrapMode="none" truncate={idx === parts.length - 1}>
                              {String(p.text ?? "")}
                            </text>
                          ))}
                        </box>
                      </box>
                    )
                  }
                  const leftStr = joined.slice(0, sep)
                  const rightStr = joined.slice(sep + 3)
                  if (!rightStr) {
                    return (
                      <box flexDirection="row" justifyContent="space-between" minWidth={0}>
                        <box flexDirection="row" flexGrow={1} minWidth={0}>
                          {parts.map((p, idx) => (
                            <text fg={p.fg} wrapMode="none" truncate={idx === parts.length - 1}>
                              {String(p.text ?? "")}
                            </text>
                          ))}
                        </box>
                      </box>
                    )
                  }
                  let acc = 0
                  const leftParts: Array<{ text: string; fg: string }> = []
                  let rightFg = th.muted
                  for (const p of parts) {
                    const start = acc
                    const end = acc + p.text.length
                    if (start < leftStr.length) {
                      leftParts.push({ text: p.text.slice(0, leftStr.length - start), fg: p.fg })
                    }
                    if (sep >= start && sep < end) rightFg = p.fg
                    acc = end
                  }
                  return (
                    <box flexDirection="row" justifyContent="space-between" minWidth={0}>
                      <box flexDirection="row" flexGrow={1} minWidth={0}>
                        {leftParts.map((p, idx) => (
                          <text fg={p.fg} wrapMode="none" truncate={idx === leftParts.length - 1}>
                            {String(p.text ?? "")}
                          </text>
                        ))}
                      </box>
                      <text fg={rightFg} flexShrink={0} wrapMode="none">
                        {rightStr}
                      </text>
                    </box>
                  )
                })() : (() => {
                  // Metric rows: label left, value right on the same line,
                  // both muted unless tone says otherwise (todo dots).
                  const [k, v] = splitRow(l)
                  const fg = safeCall(`row:${props.id}.tone`, () => props.tone?.(l) ?? th.muted, th.muted)
                  return v ? (
                    <box flexDirection="row" justifyContent="space-between" minWidth={0}>
                      <text fg={fg} flexGrow={1} minWidth={0} wrapMode="none" truncate>
                        {k}
                      </text>
                      <text fg={fg} flexShrink={0} wrapMode="none">
                        {v}
                      </text>
                    </box>
                  ) : (
                    <text fg={fg} wrapMode="none" truncate>
                      {k}
                    </text>
                  )
                })()
              })
            })()}
          </box>
        ) : null}
      </box>
      )
    }

    // ---- the side panel: opencode's own sidebar, our rows ---------------
    try {
      ctx.ui.slot({
        append: "sidebar.content",
        render: (props: Rec) => {
          rendered(props)
          try {
            // Every closure below starts with a tracked read (view.rev) — see
            // the note on Row() for why that is required.
            const total = (): number => {
              void view.rev
              return totalTokens(data.tokens)
            }
            /** Window occupancy: the last message, never the lifetime total. */
            const used = (): number => {
              void view.rev
              return Number(data.contextUsed ?? 0) || 0
            }
            const pct = (): number => {
              void view.rev
              return data.contextLimit > 0 ? Math.min(100, Math.round((used() / data.contextLimit) * 100)) : 0
            }
            const windowValue = (): string => {
              void view.rev
              if (!data.tokens) return "—"
              // The last turn's speed rides here, ahead of the bar — one
              // value string, still right-pinned under the existing pressure
              // tint. Only a real measurement shows: without one this is
              // byte-identical to the bar (or token count) below.
              const rate = String(data.currentRate ?? "")
              const prefix = /^\d[\d,]* tok\/s$/.test(rate) ? `${rate} ` : ""
              return data.contextLimit > 0 ? `${prefix}${bar(pct())} ${pct()}%` : `${prefix}${kfmt(used())} tok`
            }
            /** Pressure tint: quiet until the window is actually filling up. */
            const windowFg = (): string => {
              void view.rev
              if (!data.tokens) return th.muted
              return pct() >= 80 ? th.warn : pct() >= 60 ? th.base : ok
            }
            const windowLines = (): string[] => {
              void view.rev
              if (!data.tokens) return []
              const out: string[] = []
              if (data.contextLimit > 0) {
                out.push(`${numfmt(used())} / ${numfmt(data.contextLimit)} in context`)
              }
              out.push(`${data.model || "model —"}`)
              out.push(`agent ${data.agent || "—"}`)
              if (data.lastCompaction) out.push(`brief: ${data.lastCompaction} retained`)
              return out
            }
            /**
             * The ONE actionable thing to do next — derived ONLY from what this
             * panel already reads (view.note / data.todos / contextLimit+pct /
             * view.waits / view.workersActive), so it costs no new read, query,
             * import, or poll. A deterministic priority ladder, first match wins;
             * side-effect free — it BUILDS the action thunk, the Next row runs it
             * on click. Returns null when no signal applies, so the row hides
             * entirely (a section with nothing to say is not honesty). Starts
             * with a tracked read like every row closure (see Row()).
             */
            const nextStep = (): null | { text: string; action: () => void } => {
              void view.rev
              // 1. a load failure already surfaced in-panel -> re-run the refresh.
              if (view.note) return { text: "retry the failed scan", action: retryScan }
              // 2. an unfinished todo (the in-progress/pending marks) -> finish it.
              const todo = (data.todos as string[]).find((t) => {
                const mark = String(t).slice(0, 1)
                return mark === TODO_MARKS.in_progress || mark === TODO_MARKS.pending
              })
              if (todo) {
                const sp = todo.indexOf(" ")
                return {
                  text: `finish: ${wcut(sp >= 0 ? todo.slice(sp + 1) : todo, 26)}`,
                  action: () => openRow("todo"),
                }
              }
              // 3. window filling up -> compact soon (opencode owns compaction).
              if (data.contextLimit > 0 && pct() >= 80) {
                return { text: `compact soon — ${pct()}% used`, action: suggestCompact }
              }
              // 4. pending waits -> open the Waits row.
              const waits = Number(view.waits ?? 0) || 0
              if (waits > 0) {
                return {
                  text: `${waits} wait${waits === 1 ? "" : "s"} pending`,
                  action: () => openRow("waits"),
                }
              }
              // 5. active workers -> open the Workers row.
              const workers = Number(view.workersActive ?? 0) || 0
              if (workers > 0) {
                return {
                  text: `${workers} worker${workers === 1 ? "" : "s"} running`,
                  action: () => openRow("workers"),
                }
              }
              return null
            }
            const tokenValue = (): string => {
              void view.rev
              const t = data.tokens
              if (!t) return "—"
              const cost = Number(data.cost ?? 0)
              // A zero spend is not a price: show the tokens alone (the old
              // "$0.0000" read as broken currency, not as free).
              return cost > 0 ? `${kfmt(total())} · $${cost.toFixed(4)}` : `${kfmt(total())} tok`
            }
            const tokenLines = (): string[] => {
              void view.rev
              const t = data.tokens
              if (!t) return []
              const cache = t.cache ?? {}
              // One label/value pair per line. splitRow() justifies at the
              // FIRST " · ", so a packed pair truncated into "input 897,811
              // output 60,762" — label and value jammed together. The subagent
              // note folds onto the output line; no cost line (it is the row's
              // value already). Cache write only when nonzero.
              const subN = data.subCount ?? 0
              const incl = subN > 0 ? ` (incl. ${subN} subagent${subN === 1 ? "" : "s"})` : ""
              const out = [
                `input · ${numfmt(t.input)}`,
                `output · ${numfmt(t.output)}${incl}`,
                `reasoning · ${numfmt(t.reasoning)}`,
                `cache · ${kfmt(cache.read)}`,
              ]
              // A capped family is never silent: the rows above cover only
              // the first FAM_CAP children, so the total is short of the
              // whole family by exactly this many sessions — say so, the way
              // DETAIL_LIMIT's "+N more" does, rather than let the number
              // read as complete. Placed inside the detail window (before the
              // optional lines) so it can never hide behind "… +N more".
              if (data.famHidden > 0) out.push(`+${data.famHidden} more sessions · not in token totals`)
              if (Number(cache.write ?? 0) > 0) out.push(`cache write · ${numfmt(cache.write)}`)
              // The session's shape, not just its total: output tokens per
              // assistant step, oldest first. Drawn from the messages this
              // pass already walked, and omitted until there are two points
              // (a one-cell sparkline is noise).
              if (Array.isArray(data.spark) && data.spark.length >= 2) {
                out.push(`recent · ${spark(data.spark)}`)
              }
              // The children-only split of the same totals, so the family
              // number above stays traceable — one line per field, never
              // packed mid-line. subSplit is absent on hosts without family
              // discovery (and when no child exists) — then the lines are
              // dropped, never shown as fake zeros.
              if (data.subSplit && subN > 0) {
                out.push(`↳ workers input · ${numfmt(data.subSplit.input)}`)
                out.push(`↳ workers output · ${numfmt(data.subSplit.output)}`)
              }
              // The value above is session + subagents; say what the workers
              // contributed so the family total is traceable, not mysterious.
              if (subN > 0) {
                out.push(`+ ${subN} subagent${subN === 1 ? "" : "s"} · ${numfmt(data.subTokens)} tok`)
              }
              return out
            }
            return (
              <box flexDirection="column">
                {/* Header: brand + at-a-glance, in opencode's own one-line
                    label/value grammar. It never says "no session" — the id is
                    either known or simply not shown. The separator is a
                    CHARACTER, not the box's `gap`: opencode did not space these
                    texts, and the header rendered `harnessses_f2900e24` (live,
                    2.0.18). So the brand carries the space and the tail the `·`,
                    as literals — the line then reads the same on a host that
                    honours `gap` and one that drops it. */}
                <box flexDirection="row" minWidth={0}>
                  {/* The wordmark is a hue wheel: one cell per character, walked
                      one step per animation frame. It is the panel's "alive"
                      tell that costs no width — the session id follows it. */}
                  {gradient("harness", Number(view.frame ?? 0)).map((p) => (
                    <text fg={p.fg} bold flexShrink={0} wrapMode="none">
                      {p.text}
                    </text>
                  ))}
                  <text fg={th.muted} flexShrink={0} wrapMode="none">
                    {" · "}
                  </text>
                  <text fg={view.note ? th.warn : th.muted} flexGrow={1} wrapMode="none" truncate>
                    {(() => {
                      const tail = view.note ? cut(view.note, 40) : view.sessionID || ""
                      return tail
                    })()}
                  </text>
                  {view.scanning ? (
                    <text fg={ACCENT.window} flexShrink={0} wrapMode="none">
                      {` ${spin(Number(view.frame ?? 0))}`}
                    </text>
                  ) : null}
                  {(() => {
                    // A dot that lingers a couple of seconds after a load: the
                    // numbers visibly refreshed instead of silently mutating.
                    void view.frame
                    return Date.now() - Number(data.loadedAt ?? 0) < 2600
                  })() ? (
                    <text
                      fg={mixHex(ACCENT.next, "#ffffff", Number(view.frame ?? 0) % 2 ? 0.15 : 0.55)}
                      flexShrink={0}
                      wrapMode="none"
                    >
                      {" ●"}
                    </text>
                  ) : null}
                </box>
                {/* FEATURE 2: one warn line directly under the header, only
                    while the loaded panel is older than the file on disk (see
                    panelStale). No placeholder when fresh; never view.note —
                    that stays the load-error channel. */}
                {panelStale ? (
                  <text fg={th.warn} wrapMode="none" truncate flexShrink={0}>
                    {"restart opencode — panel update pending"}
                  </text>
                ) : null}

                <Row
                  id="next"
                  icon="◆"
                  accent={ACCENT.next}
                  label="Next"
                  value={() => {
                    void view.rev
                    return nextStep()?.text ?? ""
                  }}
                  valueParts={() => {
                    void view.rev
                    const s = nextStep()
                    if (!s) return []
                    // Only the action carries colour: warning for a problem to fix
                    // (a load error, or window pressure), accent for the step.
                    const fg = view.note || (data.contextLimit > 0 && pct() >= 80) ? warn : ACCENT.next
                    return segs([[s.text, fg]])
                  }}
                  hide={() => {
                    void view.rev
                    return nextStep() === null
                  }}
                  lines={() => {
                    void view.rev
                    // FEATURE 1: one muted detail line — the most relevant
                    // durable LESSON to the Next step (and the active todo),
                    // or nothing. Reads only the cached MEMORY.md entries and
                    // fields the panel already populated; empty match renders
                    // nothing, and DETAIL_LIMIT already carries "+N more".
                    const activeTodo = (data.todos as string[]).find((t) => {
                      const mark = String(t).slice(0, 1)
                      return mark === TODO_MARKS.in_progress || mark === TODO_MARKS.pending
                    })
                    const query = `${nextStep()?.text ?? ""} ${activeTodo ?? ""}`
                    const lesson = pickLesson(lessonsCache ?? [], query)
                    return lesson ? [lesson] : []
                  }}
                  empty="(no next step)"
                  onActivate={() => {
                    const s = nextStep()
                    s?.action?.()
                  }}
                />
                <Row
                  id="window"
                  icon="▣"
                  accent={ACCENT.window}
                  label="Window"
                  value={windowValue}
                  valueFg={windowFg}
                  lines={windowLines}
                  hide={() => {
                    void view.rev
                    // Tokens can exist while the LAST assistant step measured
                    // no context (an old/compacted session): "0 tok" is not a
                    // stat, so the row leaves instead of printing it.
                    return !data.tokens || used() <= 0
                  }}
                  empty="(no context data yet)"
                />
                <Row
                  id="tokens"
                  icon="◈"
                  accent={ACCENT.tokens}
                  label="Tokens"
                  value={tokenValue}
                  lines={tokenLines}
                  hide={() => {
                    void view.rev
                    return !data.tokens
                  }}
                  lineParts={(l) => {
                    // Metrics read muted on the left, accent on the right — the
                    // same justified grammar, one colour per half.
                    const i = l.indexOf(" · ")
                    return i < 0
                      ? segs([[l, th.muted]])
                      : segs([[l.slice(0, i), th.muted], [l.slice(i, i + 3), ACCENT.tokens], [l.slice(i + 3), ACCENT.tokens]])
                  }}
                  empty="(no usage yet)"
                />
                <Row
                  id="models"
                  icon="✦"
                  accent={ACCENT.models}
                  label="Models"
                  value={() => {
                    void view.rev
                    const p = view.providers ?? 0
                    return `${view.models} model${view.models === 1 ? "" : "s"} · ${p} provider${p === 1 ? "" : "s"}`
                  }}
                  lines={() => {
                    void view.rev
                    return data.steps.map((s: Rec) => String(s.row))
                  }}
                  hide={() => {
                    void view.rev
                    return !(view.models ?? 0)
                  }}
                  lineParts={(l) => {
                    const i = l.indexOf(" · ")
                    return i < 0
                      ? segs([[l, th.muted]])
                      : segs([[l.slice(0, i), th.muted], [l.slice(i, i + 3), ACCENT.models], [l.slice(i + 3), ACCENT.models]])
                  }}
                  empty="(none used in this session)"
                />
                {/* The project's stage plan, not this session's todo: the
                    orchestrator reads the same document at task start, so the
                    panel shows the order it is following (and any SKIPPED
                    stage) instead of a prompt constant nobody can inspect. */}
                <Row
                  id="pipeline"
                  icon="≡"
                  accent={ACCENT.pipeline}
                  label="Pipeline"
                  value={() => {
                    void view.rev
                    return data.pipelineValue || "…"
                  }}
                  lines={() => {
                    void view.rev
                    return data.pipeline
                  }}
                  hide={() => {
                    void view.rev
                    return !data.pipeline.length
                  }}
                  empty="(reading the stage plan…)"
                  // The stage number carries the flow; everything after it is
                  // explanation and reads muted, like the other rows.
                  lineParts={(l) => {
                    const head = l.slice(0, 2)
                    return /^\d/.test(l)
                      ? segs([[head, ACCENT.pipeline], [l.slice(2), th.muted]])
                      : segs([[l, th.muted]])
                  }}
                />
                <Row
                  id="todo"
                  icon="◧"
                  accent={ACCENT.todo}
                  label="Todo"
                  value={() => {
                    void view.rev
                    void view.frame
                    const n = view.todos ?? 0
                    const done = view.todosDone ?? 0
                    const pc = n ? Math.round((done / n) * 100) : 0
                    return `${done}/${n} ${abar(pc, 5, Number(view.frame ?? 0))}${view.todosProject ? " · project" : ""}`
                  }}
                  hide={() => {
                    void view.rev
                    return !(view.todos ?? 0)
                  }}
                  lines={() => {
                    void view.rev
                    return data.todos
                  }}
                  empty="(none in this session)"
                  tone={(l) => (l.startsWith("●") ? ok : l.startsWith("◐") ? warn : l.startsWith("○") ? th.muted : l.startsWith("✕") ? bad : th.muted)}
                />
                {/* Project-wide, unlike the rows above: the server half records a
                    worker when the `task` tool starts it, so the pool belongs to
                    the project, not to this session. */}
                <Row
                  id="workers"
                  icon="✱"
                  accent={ACCENT.workers}
                  label="Workers"
                  // A live worker is the one thing on this panel that is really
                  // moving, so its dot breathes: bright on even frames, dimmed
                  // on odd ones. Idle stays a steady hollow dot.
                  valueParts={() => {
                    void view.rev
                    void view.frame
                    const n = Number(view.workersActive ?? 0) || 0
                    const dim = mixHex(ACCENT.workers, "#000000", 0.55)
                    const dot = n ? (Number(view.frame ?? 0) % 2 ? ACCENT.workers : dim) : th.muted
                    return segs([[n ? "●" : "○", dot], [` ${n ? `${n} active` : "idle"}`, n ? ACCENT.workers : th.muted]])
                  }}
                  hide={() => {
                    void view.rev
                    return !view.workers
                  }}
                  lines={() => {
                    void view.rev
                    return data.workers
                  }}
                  empty="(no workers in this project)"
                  lineParts={(l) => {
                    const i = l.indexOf(" ")
                    const mark = i > 0 ? l.slice(0, i) : l
                    const rest = i > 0 ? l.slice(i + 1) : ""
                    const j = rest.indexOf(" · ")
                    // The dot carries the state colour; the name and the status
                    // read muted.
                    const markFg =
                      mark === "●" ? ok
                        : mark === "✕" ? bad
                          : mark === "◐" || mark === "!" ? warn
                            : th.muted
                    if (j < 0) return segs([[l, th.muted]])
                    return segs([[mark + " ", markFg], [rest.slice(0, j), th.muted], [rest.slice(j), th.muted]])
                  }}
                />
                {/* Project-wide like Workers above: a countdown belongs to the
                    project, not to whichever session started it. Hidden while
                    empty, auto-expanded while anything is pending (see load). */}
                <Row
                  id="waits"
                  icon="◔"
                  accent={ACCENT.waits}
                  label="Waits"
                  value={() => {
                    void view.rev
                    const n = view.waits ?? 0
                    return n === 1 ? "1 waiting" : `${n} waiting`
                  }}
                  valueFg={() => {
                    void view.rev
                    void view.frame
                    return Number(view.frame ?? 0) % 2 ? ACCENT.waits : mixHex(ACCENT.waits, "#000000", 0.45)
                  }}
                  hide={() => {
                    void view.rev
                    return !(view.waits ?? 0)
                  }}
                  lines={() => {
                    void view.rev
                    return liveWaits()
                  }}
                  // The live mark and the countdown carry the accent; the label
                  // stays quiet so a long name cannot outshine its deadline.
                  lineParts={(l) => {
                    const head = l.slice(0, 2)
                    const rest = l.slice(2)
                    const i = rest.indexOf(" · ")
                    if (head !== "◐ ") return segs([[l, th.muted]])
                    return i < 0
                      ? segs([[head, ACCENT.waits], [rest, th.muted]])
                      : segs([
                          [head, ACCENT.waits],
                          [rest.slice(0, i), th.muted],
                          [rest.slice(i), ACCENT.waits],
                        ])
                  }}
                  empty="(no waits pending)"
                />
                <Row
                  id="files"
                  icon="⎇"
                  accent={ACCENT.files}
                  label="Files"
                  value={() => {
                    void view.rev
                    const changed = data.files.length
                    if (!changed) return "clean"
                    const add = data.files.reduce((sum, r) => sum + Number(r.additions ?? 0), 0)
                    const del = data.files.reduce((sum, r) => sum + Number(r.deletions ?? 0), 0)
                    return `${changed} changed · +${add} -${del}`
                  }}
                  // A repository the host cannot read is not a stat: it says
                  // nothing about the work, so the row disappears instead of
                  // spending a line on "unavailable". A known-clean tree is
                  // still a real signal and stays (a calm green check).
                  valueParts={() => {
                    void view.rev
                    if (!data.files.length) return segs([["✓ clean", ok]])
                    const changed = data.files.length
                    const add = data.files.reduce((sum, r) => sum + Number(r.additions ?? 0), 0)
                    const del = data.files.reduce((sum, r) => sum + Number(r.deletions ?? 0), 0)
                    return segs([
                      [`${changed} changed`, ACCENT.files],
                      [" · ", th.muted],
                      [`+${add}`, ok],
                      [" ", th.muted],
                      [`-${del}`, bad],
                    ])
                  }}
                  hide={() => {
                    void view.rev
                    return !data.vcsKnown
                  }}
                  lines={() => {
                    void view.rev
                    if (!data.files.length) return ["(no working-copy changes)"]
                    // Churn first: the file that moved the most is the one you
                    // want above the fold, not whichever git listed first.
                    const rows = [...data.files].sort(
                      (a, b) =>
                        Number(b.additions ?? 0) + Number(b.deletions ?? 0) -
                        (Number(a.additions ?? 0) + Number(a.deletions ?? 0)),
                    )
                    return rows.slice(0, 5).map((r) =>
                      `${String(r.status ?? "?")[0].toUpperCase()} ${wcut(String(r.file ?? ""), 22).padEnd(22)} +${String(Number(r.additions ?? 0)).padStart(4)} -${String(Number(r.deletions ?? 0)).padStart(4)}`,
                    )
                  }}
                  empty="(clean)"
                  lineParts={(l) => {
                    if (l.startsWith("(")) return segs([[l, th.muted]])
                    const letter = l.slice(0, 1)
                    const letterFg = letter === "M" ? warn : letter === "A" ? ok : letter === "D" ? bad : th.muted
                    const plus = l.lastIndexOf(" +")
                    const minus = l.lastIndexOf(" -")
                    if (plus < 2 || minus <= plus) return segs([[l, th.muted]])
                    return segs([
                      [letter + " ", letterFg],
                      [l.slice(2, plus), th.muted],
                      [l.slice(plus, minus), ok],
                      [l.slice(minus), bad],
                    ])
                  }}
                />
                <Row
                  id="skills"
                  icon="✧"
                  accent={ACCENT.skills}
                  label="Skills"
                  // The value keeps the installed count (it is the inventory);
                  // the EXPANDED list is the session's actual usage, because
                  // the catalogue is not what you came here to read.
                  value={() => {
                    void view.rev
                    const used = data.skillsUsed.length
                    const installed = view.skills ?? 0
                    return used ? `${used} used · ${installed} installed` : `${installed} installed`
                  }}
                  lines={() => {
                    void view.rev
                    // Cold stores answer empty on the first pass: while the
                    // slow half has not latched, say syncing rather than
                    // claiming nothing was used.
                    if (!data.skillsUsed.length && !data.skills.length && !view.scanned) return ["syncing…"]
                    // Newest load first, `●` on the one most recently opened.
                    return data.skillsUsed.map((s, i) => `${i === 0 ? "●" : "▪"} ${s}`)
                  }}
                  empty="(none used this session)"
                  action={() => openFolder("skills")}
                  // The mark carries the accent, the name stays quiet: a long
                  // list of skills should not read as a wall of colour.
                  lineParts={(l) => {
                    const head = l.slice(0, 2)
                    return head === "● " || head === "▪ "
                      ? segs([[head, ACCENT.skills], [l.slice(2), th.muted]])
                      : segs([[l, th.muted]])
                  }}
                />
                <Row
                  id="agents"
                  icon="◉"
                  accent={ACCENT.agents}
                  label="Agents"
                  // Same split as Skills: inventory in the value, the agents
                  // this session actually ran in the detail list.
                  value={() => {
                    void view.rev
                    const used = data.agentsUsed.length
                    const avail = view.agents ?? 0
                    return used ? `${used} used · ${avail} available` : `${avail} available`
                  }}
                  lines={() => {
                    void view.rev
                    // Active agent first and marked; subagents it spawned in
                    // the family follow with the used mark.
                    const cur = data.agent
                    return [...data.agentsUsed]
                      .sort((a, b) => Number(b === cur) - Number(a === cur))
                      .map((a) => `${a === cur ? "●" : "◆"} ${a}`)
                  }}
                  empty="(none used in this session)"
                  action={() => openFolder("agents")}
                  // The active dot carries the success colour; a used subagent
                  // keeps the row accent; names read muted.
                  lineParts={(l) => {
                    const dot = l.slice(0, 1)
                    return segs([[dot + " ", dot === "●" ? ok : ACCENT.agents], [l.slice(2), th.muted]])
                  }}
                />
                <Row
                  id="memory"
                  icon="❖"
                  accent={ACCENT.memory}
                  label="Memory"
                  value={() => {
                    void view.rev
                    const all = view.facts ?? 0
                    // A note is turn activity, not knowledge. Saying both out
                    // loud ("11 facts · 70 notes") explains why a store of 81
                    // rows prints four lines; calling every note a fact was
                    // the old "81 facts" that told you nothing.
                    const notes = Math.min(all, view.notes ?? 0)
                    const known = all - notes
                    const word = (n: number, w: string) => `${n} ${w}${n === 1 ? "" : "s"}`
                    if (known && notes) return `${word(known, "fact")} · ${word(notes, "note")}`
                    return notes ? word(notes, "note") : word(known, "fact")
                  }}
                  hide={() => {
                    void view.rev
                    return !(view.facts ?? 0)
                  }}
                  lines={() => {
                    void view.rev
                    const state = [] as string[]
                    // The last risk verdict is the one line that asks you to
                    // act, so it leads — named plainly instead of the old
                    // "last risk: elevated · ask" jargon.
                    if (data.lastRisk) state.push(`⚠ Risk ${data.lastRisk}`)
                    return [...state, ...data.facts]
                  }}
                  empty="(nothing remembered yet)"
                  // "✕ Blocked  bun is not installed" — mark and kind carry the
                  // colour, the fact reads muted. Mark+label are ONE segment on
                  // purpose: the host trims whitespace at a segment boundary,
                  // which rendered "✓Fixed" until they were joined.
                  lineParts={(l) => {
                    if (l.startsWith("…")) return segs([[l, th.muted]])
                    const i = l.indexOf(" ")
                    const mark = i > 0 ? l.slice(0, i) : l
                    const rest = i > 0 ? l.slice(i + 1) : ""
                    const markFg =
                      mark === "✕" ? bad
                        : mark === "⚠" ? warn
                          : mark === "✓" || mark === "●" ? ok
                            : mark === "◐" ? warn
                              : mark === "⚑" || mark === "✧" ? ACCENT.memory
                                : th.muted
                    const j = rest.indexOf(" ")
                    const head = j > 0 ? rest.slice(0, j) : rest
                    const body = j > 0 ? rest.slice(j) : ""
                    return segs([[`${mark} ${head}`, markFg], [body, th.muted]])
                  }}
                />
              </box>
            )
          } catch (e) {
            return <text fg={th.warn}>harness panel: {short(e)}</text>
          }
        },
      })
      const openCount = () => (Array.isArray(view.open) ? view.open.length : 0)
      ctx.ui.slot({
        append: "sidebar.footer",
        render: () => (
          // Calm when collapsed, stronger once rows are open — colour only.
          <text fg={openCount() ? th.base : th.muted} wrapMode="none" truncate>
            {`harness · live${openCount() ? ` · ${openCount()} expanded` : " · click a row"}`}
          </text>
        ),
      })
    } catch (e) {
      log(`sidebar slots failed: ${short(e)}`)
    }

    const headline = () => {
      void view.rev // tracked read: repaint when a load lands
      const t = data.tokens
      const totalTok = totalTokens(t)
      if (totalTok > 0) {
        // What you want at a glance: window pressure first, spend second, and
        // the lifetime total demoted — it only ever grows, so leading with it
        // made the chip read as "always the same big number".
        const p =
          data.contextLimit > 0
            ? Math.min(100, Math.round((Number(data.contextUsed ?? 0) / data.contextLimit) * 100))
            : 0
        const ctx = data.contextLimit > 0 ? `${p}% ctx · ` : ""
        // Spend only when there is one: a free model should not read as $0.00.
        const spend = Number(data.cost ?? 0) > 0 ? `$${Number(data.cost ?? 0).toFixed(2)} · ` : ""
        return `harness · ${ctx}${spend}${kfmt(totalTok)} tok`
      }
      // No session yet: the skill/fact stores are location-scoped and empty at
      // the default location, so counting them here would print a misleading
      // "0 skills" next to a plugin that ships a skill pack.
      if (!view.sessionID) return "harness · click for stats"
      const bits = [
        (view.skills ?? 0) > 0 ? `${view.skills} skills` : "",
        (view.facts ?? 0) > 0 ? `${view.facts} facts` : "",
      ].filter((s) => s)
      return bits.length ? `harness · ${bits.join(" · ")}` : "harness · click for stats"
    }
    /**
     * Chip tint: the same pressure ramp the Window row uses, so the footer is
     * a second, one-glance copy of the thing that actually needs attention.
     * Calm (muted) until the window is half full, then amber, then red.
     */
    const chipFg = (): string => {
      void view.rev
      if (!data.tokens || !(data.contextLimit > 0)) return th.muted
      const p = Math.min(100, Math.round((Number(data.contextUsed ?? 0) / data.contextLimit) * 100))
      return p >= 80 ? th.warn : p >= 50 ? ACCENT.workers : th.muted
    }

    // ---- footer chip: headline stats, click toggles the sidebar ----------
    try {
      ctx.ui.slot({
        append: "home.footer.status",
        render: (props: Rec) => {
          rendered(props)
          return (
            // flexShrink 1 + minWidth 0 are the whole point: opencode's own
            // home footer renders its VERSION text right after this slot with
            // flexShrink 0, so a chip that refuses to shrink pushes that text
            // off the right edge — the app stops showing its own version.
            // The chip yields instead: it truncates, the version stays.
            <box flexGrow={1} flexShrink={1} minWidth={0} onMouseDown={toggleSidebar}>
              <text fg={chipFg()} wrapMode="none" truncate>
                {headline()}
              </text>
            </box>
          )
        },
      })
    } catch (e) {
      log(`footer chip failed: ${short(e)}`)
    }

    return () => {
      try {
        if (timer) clearInterval(timer)
      } catch {
        /* nothing to release */
      }
      try {
        // The frame tick is a timer like the rest: releasing it with the
        // plugin is what keeps a torn-down panel from repainting a store
        // nobody is showing.
        if (animTimer !== null) clearInterval(animTimer)
      } catch {
        /* already released */
      }
      try {
        // The one-shot nudges (message-store warm, family growth) are timers
        // too: a pending one after release would fire a pass into a plugin
        // opencode has already torn down.
        if (famTimer !== null) {
          clearTimeout(famTimer)
          famTimer = null
        }
      } catch {
        /* already fired */
      }
      stopWaitTick()
    }
  },
}

/**
 * Initial view state: which rows are expanded (`open`, a list — several at
 * once) plus the counters the rows render. `rev` is bumped on every load to
 * trigger a repaint; `scanning` is the placeholder flag (reactive, never a
 * plain var); `todoSig` is the todo list last seen (the row does not open
 * itself — opencode has its own todo UI), `waitSig` the wait set the row last
 * reacted to.
 */
function defaultSections(): Rec {
  // `frame` is the animation clock the rows read (see ANIM_MS): a plain
  // store counter, bumped only while something is worth animating.
  return { open: [] as string[], rev: 0, frame: 0, scanning: false }
}

export default HarnessTui
