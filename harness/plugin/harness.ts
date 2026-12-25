// Harness plugin for STOCK opencode v2. Installed by `harness plugin install`
// into ~/.config/opencode/plugins/ (auto-discovered, no config entry needed).
//
// Loader contract (probed on the opencode 2.x line, re-verified against the V2 docs for v2.6.7; PluginModule.load + PluginSupervisor):
//   * The default export must be an object shaped { id, setup } (or
//     { id, effect }); anything else fails the load with
//     "Plugin must export a default definition with an id and an effect or
//     setup function."
//   * `setup` runs at activation and may return a cleanup function. Returning
//     any OTHER truthy value makes the host call that value as a cleanup
//     function ("TypeError: … is not a function"), the activation dies, the
//     plugin never appears under /plugins, and session work that waits for
//     plugin activation stalls. v1 hook objects are NOT read in v2: tools,
//     skills and hooks must be registered through the ctx.* APIs below.
//   * No value-level imports: the server compiles plugins in its own registry
//     where bare specifiers do not resolve. This file imports nothing.
//
// What it registers:
//   1. skill seeding      ctx.skill.transform(editor => editor.add(skill))
//   2. native tools       ctx.tool.transform(editor => editor.add(tool))
//      skills_list / skill_view / memory_recall / models_status, plus todowrite / todoread —
//      the plan tools opencode keeps opt-in behind experimental.todo, backed by
//      the harness todo space (the same `todos` table the sidebar panel reads).
//      Background subagents are native in v2.3, so there is no `wait` tool.
//   3. output condensing  ctx.tool.hook("execute.after", fn)
//   3b. worker rows        ctx.tool.hook("execute.before", fn) inserts the
//      queued row; the execute.after hook records the child sessionID and the
//      row stays running until that child reports idle (v2.3 background).
//   3c. temp redirect      the same execute.before hook rewrites a /tmp or
//      /var/tmp path in a `shell` command to <project>/.opencode/temp, so a
//      command that hardcodes the system temp cannot escape TMPDIR
//   4. compaction brief   ctx.session.hook("compaction", fn)
//   5. auto-memory        ctx.session.hook("context", fn) — durable facts +
//      progress notes from live turns (the Python loop path is not what live
//      opencode sessions run through, so nothing else ever stores them)
//
// Provider / agents are NOT duplicated here: they come from opencode.json.

type Rec = Record<string, any>

const CONDENSE_OVER = 4000
const MAX_SKILL_CHARS = 12000
const CHILD_OUTPUT_CAP = 65536
const MIN_SECRET_VALUE_LEN = 6
// A condensation must pay for its own marker. A live session showed
// "condensed 0% (6357 → 6352)": 5 chars saved, ~90 chars of notice added, so
// the "condensed" output was longer than the raw one. A body that already
// reports its own truncation must never be cut a second time (the read tool's
// "continue with offset" anchor is what lets the agent resume).
const CONDENSE_MIN_SAVED = 400
const CONDENSE_MIN_PCT = 15
const CONDENSE_ALREADY = /\[harness: condensed|Output truncated|Continue reading with offset|\[FILE_TOO_LARGE\]|truncated at \d+ chars/
// Search results, diffs and file bodies are evidence: a head/tail cut silently
// drops the one match the agent was looking for. Keep them whole up to a hard
// cap instead of applying the line budget.
const CONDENSE_EVIDENCE = /^(?:grep|rg|cat|git)\b/
const CONDENSE_EVIDENCE_CAP = 24000
// A JSON body or a unified diff is structured evidence: a head/tail cut hides
// which key or file changed. Above the evidence cap, summarize per key/file
// instead of eliding lines; the marker names the re-run that shows the body.
const NO_FACTS = "(nothing recalled — verify from the transcript instead)"
const BRIEF_MARK = "Harness memory brief"
const ERROR_LINE = /Traceback |Error:|Exception:|FAILED|failed|AssertionError|panic:|fatal:/

// ---------------------------------------------------------------------------
// 0. Secret Broker v1 — redaction layer (RED: does NOT resolve secrets in
//    shell/file commands; placeholders are inert until Wave 2).
// ---------------------------------------------------------------------------
let SECRETS_ENABLED = true
let SECRETS_EXEC_ENABLED = true
const SECRET_VAULTS = new Map<string, {salt: string; byId: Map<string,string>; byValue: Map<string,string>; envKeyById: Map<string,string>; next: number}>()
const MAX_VAULT_SESSIONS = 64
const PLACEHOLDER_REGEX = /\[\[hb:[a-f0-9]{8}-\d+\]\]/g
const PLACEHOLDER_ONE = /^\[\[hb:[a-f0-9]{8}-\d+\]\]$/

function fnv1a16(s: string): string {
  let h = 0x811c9dc5
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i)
    h += (h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24)
    h &= 0xffff
  }
  return (h >>> 0).toString(16).padStart(4, "0")
}

function sessionSalt(sessionID: string): string {
  let random6 = ""
  try {
    const bytes = new Uint8Array(3)
    crypto.getRandomValues(bytes)
    random6 = [...bytes].map(b => b.toString(16).padStart(2, "0")).join("")
  } catch {
    random6 = Math.floor(Math.random() * 0x1000000).toString(16).padStart(6, "0")
  }
  const tag2 = fnv1a16(String(sessionID ?? "").slice(0, 32)).slice(0, 2)
  return random6 + tag2
}

function getVault(sessionID: string) {
  const existing = SECRET_VAULTS.get(sessionID)
  if (existing) {
    // Refresh LRU: a session actively using its secrets must not age out
    // behind idle sessions that merely ran ordinary redaction.
    SECRET_VAULTS.delete(sessionID)
    SECRET_VAULTS.set(sessionID, existing)
    return existing
  }
  if (SECRET_VAULTS.size >= MAX_VAULT_SESSIONS) {
    const oldest = SECRET_VAULTS.keys().next().value
    if (oldest !== undefined) SECRET_VAULTS.delete(oldest)
  }
  const created = { salt: sessionSalt(sessionID), byId: new Map(), byValue: new Map(), envKeyById: new Map(), next: 1 }
  SECRET_VAULTS.set(sessionID, created)
  return created
}

/**
 * Strip `//`/`/* *\/` comments and trailing commas outside JSON strings,
 * matching `_strip_jsonc()` in harness/config.py. A blind regex corrupts
 * `"a // b"`, `"a /* x *\/ c"` and `"v,}"`: scan with string/escape state.
 */
function stripJsonc(text: string): string {
  const src = String(text ?? "")
  const out: string[] = []
  let i = 0
  let inString = false
  const n = src.length
  while (i < n) {
    const ch = src[i]
    if (inString) {
      out.push(ch)
      if (ch === "\\" && i + 1 < n) {
        out.push(src[i + 1])
        i += 2
        continue
      }
      if (ch === '"') inString = false
      i += 1
      continue
    }
    if (ch === '"') {
      inString = true
      out.push(ch)
      i += 1
      continue
    }
    if (ch === "/" && i + 1 < n) {
      const nxt = src[i + 1]
      if (nxt === "/") {
        i += 2
        while (i < n && src[i] !== "\r" && src[i] !== "\n") i += 1
        continue
      }
      if (nxt === "*") {
        i += 2
        while (i + 1 < n && !(src[i] === "*" && src[i + 1] === "/")) i += 1
        i = i + 1 < n ? i + 2 : n
        continue
      }
    }
    out.push(ch)
    i += 1
  }
  const cleaned = out.join("")
  const out2: string[] = []
  i = 0
  inString = false
  const m = cleaned.length
  while (i < m) {
    const ch = cleaned[i]
    if (inString) {
      out2.push(ch)
      if (ch === "\\" && i + 1 < m) {
        out2.push(cleaned[i + 1])
        i += 2
        continue
      }
      if (ch === '"') inString = false
      i += 1
      continue
    }
    if (ch === '"') {
      inString = true
      out2.push(ch)
      i += 1
      continue
    }
    if (ch === ",") {
      let j = i + 1
      while (j < m && (cleaned[j] === " " || cleaned[j] === "\t" || cleaned[j] === "\r" || cleaned[j] === "\n")) j += 1
      if (j < m && (cleaned[j] === "}" || cleaned[j] === "]")) {
        i += 1
        continue
      }
    }
    out2.push(ch)
    i += 1
  }
  return out2.join("")
}

function callSessionId(event: Rec): string {
  return String(event?.sessionID ?? event?.session ?? "")
}

const CALL_SESSIONS = new Map<string, string>()
const MAX_CALL_SESSIONS = 512

function getSessionFromEvent(event: Rec): string {
  const sid = callSessionId(event)
  if (sid) return sid
  const workerIdStr = String(event?.id ?? event?.callID ?? "")
  const mapped = CALL_SESSIONS.get(workerIdStr)
  if (mapped) return mapped
  return sid
}

/** Secret Broker config: only `$HARNESS_HOME/harness.jsonc`, fail-open. */
async function loadSecretsConfig(): Promise<{enabled: boolean; execEnabled: boolean}> {
  try {
    const fs = await import("node:fs")
    const home = String(process.env.HOME ?? "")
    const harnessHome = process.env.HARNESS_HOME || (home ? `${home}/.harness` : "")
    const configFile = harnessHome ? `${harnessHome}/harness.jsonc` : ""
    if (!configFile) return { enabled: true, execEnabled: true }
    let raw = ""
    try {
      raw = fs.readFileSync(configFile, "utf8")
    } catch {
      return { enabled: true, execEnabled: true }
    }
    const stripped = stripJsonc(raw)
    const secretsMatch = stripped.match(/"secrets"\s*:\s*\{([^}]*)\}/)
    if (!secretsMatch) return { enabled: true, execEnabled: true }
    const blk = secretsMatch[1]
    const flag = (name: string): boolean => {
      const m = new RegExp(`"${name}"\\s*:\\s*(true|false)`).exec(blk)
      return m ? m[1] === "true" : true
    }
    return { enabled: flag("enabled"), execEnabled: flag("exec_enabled") }
  } catch {
    return { enabled: true, execEnabled: true }
  }
}

async function loadSecretsEnabled(_directory?: string): Promise<boolean> {
  return (await loadSecretsConfig()).enabled
}

const DETECT_PREFIXES = [
  /\bsk-[A-Za-z0-9_-]{4}[A-Za-z0-9_-]+/,
  /\bgh[pous]_[A-Za-z0-9_]{8,}/,
  /\bgithub_pat_[A-Za-z0-9_]{4,}/,
  /\bxox[bposr]-[A-Za-z0-9_-]{8,}/,
  /\bAIza[A-Za-z0-9_-]{30,}/,
  /\bAKIA[A-Za-z0-9]{16}/,
]

const DETECT_JWT = /\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b/
const DETECT_PEM = /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/
const DETECT_BEARER = /(Bearer\s+)([A-Za-z0-9._~+/=-]{10,})/
const DETECT_ENV_ASSIGN = /\b(api[_-]?key|password|passwd|secret|token|access_key|private_key|client_secret)\b\s*[:=]\s*(?:"([^"\n]*)"|'([^'\n]*)'|([^\s"'`]+))/i
const DETECT_SCHEME_PASSWORD = /([a-z][a-z0-9+.-]*:\/\/[^:]+):([^@]+)@/
// A real identifier, not just the keyword: GITHUB_TOKEN=ghp_... must yield the
// env key so the broker can match a grant. Values may be quoted; the span is
// the inner value only.
const DETECT_ENV_IDENT = /\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:"([^"\n]*)"|'([^'\n]*)'|([^\s"'`]+))/g
// A credential name carries the credential word as a whole token. The old
// substring rule saw `pat` inside `compatibility_date` and `path`, and `auth`
// inside `author`, so reading wrangler.toml returned
// compatibility_date = "[[hb:…]]" — the model then cannot read (or safely
// edit) a config it was asked to inspect. Bare `key` and arbitrary camelCase
// `*Key` (`cacheKey`, `skillKey`, `env_key`) are ordinary code identifiers,
// not credential names: only real credential tokens (and compound key names
// like `API_KEY`/`apiKey`) count.
const CRED_TOKEN = /(?:^|[_-])(?:token|secret|password|passwd|credential|private|auth|pat)$/i
const CRED_CAMEL = /(?:Token|Secret|Password|Passwd|Credential|Pat)$/
const CRED_KEY_PAIR = /(?:^|[_-])(?:api|access|private|secret|client|auth|signing|encryption|master)[_-]?key$/i
const CRED_BARE = /^(?:api[_-]?key|access[_-]?key|private[_-]?key|secret[_-]?key|client[_-]?secret|auth|pat|pgpassword|password|passwd|secret|token|credential)$/i
const CRED_NOT = /(?:[_-](?:path|dir|file|url|uri|name|id|type|date|author))$/i

function isCredentialName(name: string): boolean {
  const n = String(name ?? "").trim()
  if (!n || CRED_NOT.test(n)) return false
  return CRED_BARE.test(n) || CRED_TOKEN.test(n) || CRED_CAMEL.test(n) || CRED_KEY_PAIR.test(n)
}

/** Values that are plainly not credentials: dates, versions, flags, paths. */
function looksNonSecret(value: string): boolean {
  const v = String(value ?? "").trim()
  if (!v) return true
  if (/^\d{4}-\d{2}-\d{2}(?:[T ].*)?$/.test(v)) return true
  if (/^\d+(?:\.\d+){1,3}$/.test(v)) return true
  if (/^(?:true|false|null|none|yes|no)$/i.test(v)) return true
  if (/^(?:\.{0,2}\/|~\/|[A-Za-z]:[\\/])/.test(v)) return true
  if (/^https?:\/\//i.test(v) && !v.includes("@")) return true
  return false
}

const EXEMPT_VALUES = /\b(process\.env|os\.(?:environ|getenv)|env(?:iron)?\[|\$\{?[A-Za-z_]|<[^<>]{1,}>|your[_-]|xxx+|\*{3,}|\.{3,}|redacted|changeme|placeholder|example)\b|\[\[hb:[a-f0-9]{8}-\d+\]\]/i

/** Reject code-expression RHS punctuation and non-value shapes; returns the
 * value to redact or null. */
function cleanSecretValue(value: string): string | null {
  const v = String(value ?? "")
  if (!v || v.length < MIN_SECRET_VALUE_LEN) return null
  if (/[()\[\]{}.,;]/.test(v)) return null
  if (looksNonSecret(v)) return null
  if (EXEMPT_VALUES.test(v)) return null
  return v
}

function detectSecretSpans(text: string): Array<{start:number;end:number;envKey?:string}> {
  const spans: Array<{start:number;end:number;envKey?:string}> = []
  const t = String(text ?? "")
  for (const re of DETECT_PREFIXES) {
    let m: RegExpExecArray | null
    const regex = new RegExp(re.source, re.flags.includes("g") ? re.flags : re.flags + "g")
    while ((m = regex.exec(t)) !== null) {
      spans.push({ start: m.index, end: m.index + m[0].length })
    }
  }
  {
    const regex = new RegExp(DETECT_JWT.source, DETECT_JWT.flags.includes("g") ? DETECT_JWT.flags : DETECT_JWT.flags + "g")
    let m: RegExpExecArray | null
    while ((m = regex.exec(t)) !== null) spans.push({ start: m.index, end: m.index + m[0].length })
  }
  {
    const regex = new RegExp(DETECT_PEM.source, DETECT_PEM.flags.includes("g") ? DETECT_PEM.flags : DETECT_PEM.flags + "g")
    let m: RegExpExecArray | null
    while ((m = regex.exec(t)) !== null) spans.push({ start: m.index, end: m.index + m[0].length })
  }
  {
    const regex = new RegExp(DETECT_BEARER.source, DETECT_BEARER.flags.includes("g") ? DETECT_BEARER.flags : DETECT_BEARER.flags + "g")
    let m: RegExpExecArray | null
    while ((m = regex.exec(t)) !== null) {
      const full = m[0]
      const bearerLen = "Bearer".length + 1 // word + one space
      const tokenStart = m.index + (full.indexOf("Bearer") >= 0 ? bearerLen : 0)
      const afterBearer = full.replace(/^Bearer\s+/, "")
      spans.push({ start: tokenStart, end: tokenStart + afterBearer.length })
    }
  }
  {
    const regex = new RegExp(DETECT_ENV_ASSIGN.source, DETECT_ENV_ASSIGN.flags.includes("g") ? DETECT_ENV_ASSIGN.flags : DETECT_ENV_ASSIGN.flags + "g")
    let m: RegExpExecArray | null
    while ((m = regex.exec(t)) !== null) {
      const full = m[0]
      const rawValue = String(m[2] ?? m[3] ?? m[4] ?? "")
      const value = cleanSecretValue(rawValue)
      if (value) {
        const valueStart = m.index + full.lastIndexOf(value)
        spans.push({ start: valueStart, end: valueStart + value.length })
      }
    }
  }
  {
    const regex = new RegExp(DETECT_ENV_IDENT.source, DETECT_ENV_IDENT.flags.includes("g") ? DETECT_ENV_IDENT.flags : DETECT_ENV_IDENT.flags + "g")
    let m: RegExpExecArray | null
    while ((m = regex.exec(t)) !== null) {
      const full = m[0]
      if (!isCredentialName(String(m[1] ?? ""))) continue
      const rawValue = String(m[2] ?? m[3] ?? m[4] ?? "")
      const value = cleanSecretValue(rawValue)
      if (!value) continue
      const valueStart = m.index + full.lastIndexOf(value)
      spans.push({ start: valueStart, end: valueStart + value.length,
                   envKey: String(m[1] ?? "") })
    }
  }
  {
    const regex = new RegExp(DETECT_SCHEME_PASSWORD.source, DETECT_SCHEME_PASSWORD.flags.includes("g") ? DETECT_SCHEME_PASSWORD.flags : DETECT_SCHEME_PASSWORD.flags + "g")
    let m: RegExpExecArray | null
    while ((m = regex.exec(t)) !== null) {
      const full = m[0]
      const pwStart = m.index + full.indexOf(":") + 1
      const pwEnd = full.indexOf("@")
      if (pwEnd > pwStart) {
        const password = full.slice(full.indexOf(":") + 1, pwEnd)
        if (!EXEMPT_VALUES.test(password)) {
          spans.push({ start: pwStart, end: m.index + pwEnd })
        }
      }
    }
  }
  return spans
}

function resolveSecret(placeholder: string, sessionID: string): string | null {
  if (!placeholder || typeof placeholder !== "string") return null
  const match = placeholder.match(PLACEHOLDER_REGEX)
  if (!match) return null
  const vault = SECRET_VAULTS.get(sessionID)
  if (!vault) return null
  const id = placeholder.slice(2, -2).replace(/^hb:/, "")
  return vault.byId.get(id) || null
}

/** Session-keyed lookup. Never creates a vault: an unknown session is null. */
function resolveSecretMeta(ref: string, sessionID: string): { value: string; envKey: string } | null {
  try {
    if (!ref || typeof ref !== "string" || !PLACEHOLDER_ONE.test(ref)) return null
    const vault = SECRET_VAULTS.get(String(sessionID ?? ""))
    if (!vault) return null
    const id = ref.slice(2, -2).replace(/^hb:/, "")
    const value = vault.byId.get(id)
    if (!value) return null
    return { value, envKey: vault.envKeyById.get(id) || "" }
  } catch {
    return null
  }
}

function mergeSpans(spans: Array<{start:number;end:number;envKey?:string}>): Array<{start:number;end:number;envKey?:string}> {
  if (!spans.length) return []
  const sorted = [...spans].sort((a, b) => a.start - b.start || a.end - b.end)
  const merged: Array<{start:number;end:number;envKey?:string}> = [{ ...sorted[0] }]
  for (let i = 1; i < sorted.length; i++) {
    const last = merged[merged.length - 1]
    const cur = sorted[i]
    if (cur.start <= last.end) {
      last.end = Math.max(last.end, cur.end)
      if (!last.envKey && cur.envKey) last.envKey = cur.envKey
    } else {
      merged.push({ ...cur })
    }
  }
  return merged
}

/** base64 / urlencoded / JSON-escaped forms of a value, all mapping to the
 * same placeholder. A secret copied into any of them is still the secret. */
function derivedSecretForms(value: string): string[] {
  const out: string[] = []
  try {
    const B = (globalThis as any).Buffer
    if (B) out.push(B.from(value, "utf8").toString("base64"))
  } catch { /* Buffer unavailable */ }
  try { out.push(encodeURIComponent(value)) } catch { /* malformed */ }
  try { out.push(JSON.stringify(value).slice(1, -1)) } catch { /* malformed */ }
  return [...new Set(out)].filter(f => f && f !== value && f.length >= MIN_SECRET_VALUE_LEN)
}

function redactText(text: string, sessionID: string): string {
  if (!SECRETS_ENABLED) return String(text ?? "")
  let t = String(text ?? "")
  const existingPlaceholders = [...t.matchAll(PLACEHOLDER_REGEX)].map(m => ({ start: m.index, end: m.index + m[0].length }))
  const spans = detectSecretSpans(t)
  const merged = mergeSpans(spans)
  const filtered = merged.filter(s => {
    for (const ep of existingPlaceholders) {
      if (s.start < ep.end && s.end > ep.start) return false
    }
    return true
  })
  // Empty vaults from ordinary output must not consume one of the 64 slots;
  // create/refresh only when a span actually needs a placeholder.
  let vault = SECRET_VAULTS.get(sessionID)
  // Apply descending by start so earlier replacements don't corrupt later span indices
  const sortedFiltered = [...filtered].sort((a, b) => b.start - a.start)
  for (const span of sortedFiltered) {
    const value = t.slice(span.start, span.end)
    if (EXEMPT_VALUES.test(value)) continue
    const v = getVault(sessionID)
    vault = v
    let placeholder: string
    if (v.byValue.has(value)) {
      placeholder = v.byValue.get(value)!
      const id = placeholder.slice(2, -2).replace(/^hb:/, "")
      if (span.envKey && !v.envKeyById.has(id)) v.envKeyById.set(id, span.envKey)
    } else {
      const id = `${v.salt}-${v.next}`
      v.next++
      placeholder = `[[hb:${id}]]`
      v.byId.set(id, value)
      v.byValue.set(value, placeholder)
      if (span.envKey) v.envKeyById.set(id, span.envKey)
      for (const derived of derivedSecretForms(value)) {
        if (!v.byValue.has(derived)) v.byValue.set(derived, placeholder)
      }
    }
    const before = t.slice(0, span.start)
    const after = t.slice(span.end)
    t = before + placeholder + after
  }
  // Literal pass for values that arrive in a derived form (base64, urlencoded,
  // JSON-escaped) rather than as a detectable token. Longest first so a shorter
  // value can never eat part of a longer one.
  if (vault) {
    try {
      const entries = [...vault.byValue.entries()]
        .filter(([raw]) => raw && raw.length >= MIN_SECRET_VALUE_LEN)
        .sort((a, b) => b[0].length - a[0].length)
      for (const [raw, placeholder] of entries) {
        if (t.includes(raw)) {
          t = t.split(raw).join(placeholder)
          // Using an existing vault through its derived forms still counts as
          // activity for LRU eviction.
          SECRET_VAULTS.delete(sessionID)
          SECRET_VAULTS.set(sessionID, vault)
        }
      }
    } catch { /* redaction of derived forms is best-effort */ }
  }
  return t
}

/** Absolute curl only: a PATH lookup here would trust whatever runs first. */
async function resolveCurlPath(): Promise<string> {
  try {
    const fs = await import("node:fs")
    for (const candidate of ["/usr/bin/curl", "/bin/curl", "/usr/local/bin/curl"]) {
      if (fs.existsSync(candidate)) return candidate
    }
  } catch { /* fall through to Bun.which */ }
  const found = (globalThis as any)?.Bun?.which?.("curl")
  return found ? String(found) : ""
}

/** Literal replacement, one argv element stays one element (never re-parsed). */
function substituteRef(argv: string[], ref: string, value: string): string[] {
  return argv.map(arg => arg.replaceAll(ref, value))
}

/** Quote one curl config value. Control characters are already denied by
 * prepareSecretExec; escape backslashes/quotes so a secret can never break out
 * of the value and become a new option. */
function curlConfigValue(value: string): string {
  const v = String(value ?? "")
  if (/[\0\r\n]/.test(v)) throw new Error("control characters are not allowed")
  return `"${v.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`
}

/**
 * B6: turn an already-policy-approved curl argv into `curl -K -` config text.
 * The secret value lives only in this stdin string, never in the child argv
 * (`/proc/<pid>/cmdline`). URL entries are emitted last, as curl expects the
 * request target after its options.
 */
export function curlConfigFromArgv(argv: string[]): string {
  if (!Array.isArray(argv) || !argv.length || argv[0] !== "curl") {
    throw new Error("curl argv required")
  }
  const flagMap: Record<string, string> = {
    "-s": "silent", "--silent": "silent",
    "-S": "show-error", "--show-error": "show-error",
    "-f": "fail", "--fail": "fail", "--fail-with-body": "fail-with-body",
    "-i": "include", "--include": "include",
    "-I": "head", "--head": "head",
    "-G": "get", "--get": "get",
    "-g": "globoff", "--globoff": "globoff",
    "--compressed": "compressed", "--http1.1": "http1.1", "--http2": "http2",
  }
  const valueMap: Record<string, string> = {
    "-X": "request", "--request": "request",
    "-H": "header", "--header": "header",
    "-d": "data", "--data": "data",
    "--data-binary": "data-binary",
    "--data-raw": "data-raw",
    "-u": "user", "--user": "user",
    "--oauth2-bearer": "oauth2-bearer",
    "-A": "user-agent", "--user-agent": "user-agent",
    "--url": "url",
  }
  const lines: string[] = []
  const urls: string[] = []
  const addValue = (canonical: string, value: string) => {
    if (canonical === "url") urls.push(value)
    else lines.push(`${canonical} = ${curlConfigValue(value)}`)
  }
  let i = 1
  let endOpts = false
  while (i < argv.length) {
    const arg = String(argv[i] ?? "")
    if (endOpts) {
      urls.push(arg)
      i += 1
      continue
    }
    if (arg === "--") {
      endOpts = true
      i += 1
      continue
    }
    if (arg.startsWith("--")) {
      const eq = arg.indexOf("=")
      const name = eq >= 0 ? arg.slice(0, eq) : arg
      const inline = eq >= 0 ? arg.slice(eq + 1) : ""
      const flag = flagMap[name]
      if (flag) {
        if (eq >= 0) throw new Error(`${name} takes no value`)
        lines.push(flag)
        i += 1
        continue
      }
      const canonical = valueMap[name]
      if (!canonical) throw new Error("unsupported curl option")
      let value = inline
      if (eq >= 0) {
        i += 1
      } else {
        if (i + 1 >= argv.length) throw new Error(`${name} needs a value`)
        value = String(argv[i + 1] ?? "")
        i += 2
      }
      addValue(canonical, value)
      continue
    }
    if (arg.startsWith("-") && arg !== "-") {
      const cluster = arg.slice(1)
      let j = 0
      let consumed = false
      while (j < cluster.length) {
        const short = `-${cluster[j]}`
        const flag = flagMap[short]
        if (flag) {
          lines.push(flag)
          j += 1
          continue
        }
        const canonical = valueMap[short]
        if (!canonical) throw new Error("unsupported curl option")
        const rest = cluster.slice(j + 1)
        let value = rest
        if (rest) {
          i += 1
        } else {
          if (i + 1 >= argv.length) throw new Error(`${short} needs a value`)
          value = String(argv[i + 1] ?? "")
          i += 2
        }
        addValue(canonical, value)
        consumed = true
        break
      }
      if (!consumed) i += 1
      continue
    }
    urls.push(arg)
    i += 1
  }
  for (const url of urls) lines.push(`url = ${curlConfigValue(url)}`)
  return `${lines.join("\n")}\n`
}

/**
 * Read a child pipe with a hard byte cap; on overflow kill the child and
 * cancel the stream. Never buffers more than CHILD_OUTPUT_CAP bytes.
 */
async function readPipeCapped(
  stream: any,
  onOverflow: () => void,
): Promise<{ text: string; truncated: boolean }> {
  if (!stream) return { text: "", truncated: false }
  const reader = typeof stream.getReader === "function" ? stream.getReader() : null
  if (!reader) return { text: "", truncated: false }
  const decoder = new TextDecoder()
  let text = ""
  let bytes = 0
  let truncated = false
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      if (!value || !value.byteLength) continue
      const remaining = CHILD_OUTPUT_CAP - bytes
      if (value.byteLength > remaining) {
        if (remaining > 0) {
          text += decoder.decode(value.subarray(0, remaining), { stream: true })
          bytes += remaining
        }
        truncated = true
        onOverflow()
        try { await reader.cancel() } catch { /* already closed */ }
        break
      }
      bytes += value.byteLength
      text += decoder.decode(value, { stream: true })
    }
    if (!truncated) text += decoder.decode()
  } catch {
    truncated = true
  } finally {
    try { reader.releaseLock() } catch { /* already released */ }
  }
  return { text: text.slice(0, CHILD_OUTPUT_CAP), truncated }
}

/**
 * Bun.spawn with a stripped environment, no shell, trusted cwd, bounded
 * piped output, optional stdin feed and a hard kill timer.
 */
async function runSecret(cmd: string[], budgetMs: number, feed?: string): Promise<{ code: number; stdout: string; stderr: string; truncated: boolean }> {
  const bun = (globalThis as any)?.Bun
  if (!bun?.spawn) {
    return { code: -1, stdout: "", stderr: "Bun.spawn unavailable", truncated: false }
  }
  const proc = bun.spawn(cmd, {
    stdin: feed === undefined ? "ignore" : "pipe",
    stdout: "pipe",
    stderr: "pipe",
    cwd: "/",
    env: { PATH: "/usr/bin:/bin", HOME: "/nonexistent", LANG: "C" },
  })
  const kill = () => {
    try { proc.kill(9) } catch { /* already gone */ }
  }
  const timer = setTimeout(kill, Math.max(1, budgetMs))
  try {
    const feedDone = feed === undefined ? Promise.resolve() : (async () => {
      try {
        proc.stdin.write(feed)
        await proc.stdin.end()
      } catch {
        /* the child closed stdin early */
      }
    })()
    const [outRes, errRes, code] = await Promise.all([
      readPipeCapped(proc.stdout, kill),
      readPipeCapped(proc.stderr, kill),
      proc.exited,
      feedDone,
    ])
    return {
      code: Number(code) || 0,
      stdout: outRes.text,
      stderr: errRes.text,
      truncated: outRes.truncated || errRes.truncated,
    }
  } finally {
    clearTimeout(timer)
  }
}

/**
 * Pre-substitution validation. The secret value is looked up from the CURRENT
 * session's vault only; model input never names the session or the value.
 */
async function prepareSecretExec(input: Rec, sessionID: string): Promise<
  { ok: true; ref: string; envKey: string; value: string; argv: string[]; curlPath: string } |
  { ok: false; reason: string }
> {
  try {
    const ref = String(input?.ref ?? "")
    if (!PLACEHOLDER_ONE.test(ref)) return { ok: false, reason: "malformed secret reference" }
    if (!Array.isArray(input?.argv) || !input.argv.every((a: any) => typeof a === "string")) {
      return { ok: false, reason: "argv must be an array of strings" }
    }
    const argv = input.argv.map((a: string) => String(a))
    if (!argv.length) return { ok: false, reason: "argv is empty" }
    if (argv[0] !== "curl") return { ok: false, reason: "only curl is allowed" }
    const meta = resolveSecretMeta(ref, sessionID)
    if (!meta) return { ok: false, reason: "unknown secret reference for this session" }
    if (!meta.envKey) return { ok: false, reason: "the reference has no env key — grant it by assignment (KEY=value) first" }
    const occurrences = argv.reduce((n, arg) => n + arg.split(ref).length - 1, 0)
    if (occurrences !== 1) return { ok: false, reason: "the secret reference must occur exactly once" }
    if (argv.some(arg => /[\0\r\n]/.test(arg)) || /[\0\r\n]/.test(meta.value)) {
      return { ok: false, reason: "control characters are not allowed" }
    }
    const curlPath = await resolveCurlPath()
    if (!curlPath) return { ok: false, reason: "curl was not found at an absolute path" }
    return { ok: true, ref, envKey: meta.envKey, value: meta.value, argv, curlPath }
  } catch (e) {
    return { ok: false, reason: short(e) }
  }
}

/** The Python policy is authoritative; an unparseable answer is a deny. */
async function secretPolicy(payload: Rec, directory: string): Promise<Rec> {
  try {
    const out = await runBudget([
      await harnessPython(), "-P", "-m", "harness", "--root", directory,
      "secret", "check", JSON.stringify(payload), "--json",
    ], 10000)
    const parsed = JSON.parse(String(out.text ?? "").trim())
    return parsed && typeof parsed === "object" ? parsed : { allow: false, reason: "empty policy answer", rule: "policy" }
  } catch (e) {
    return { allow: false, reason: `policy unavailable: ${short(e)}`, rule: "policy" }
  }
}

function redactTextSafe(text: string, sessionID: string): string {
  try {
    return redactText(text, sessionID)
  } catch {
    // Fail closed: if redaction itself throws, never hand back raw text.
    return "[redacted]"
  }
}

function redactToolResult(event: Rec, sessionID: string): void {
  try {
    if (!event || typeof event !== "object") return
    const sid = sessionID || callSessionId(event)
    const result = event.result
    if (result && typeof result === "object") {
      const content = result.content
      if (Array.isArray(content)) {
        for (const part of content) {
          if (part && part.type === "text" && typeof part.text === "string") {
            part.text = redactTextSafe(part.text, sid)
          }
        }
      }
    }
  } catch {
    // Never break
  }
}

function handleToolResult(event: Rec, sessionID: string): void {
  try {
    const sid = sessionID || getSessionFromEvent(event)
    redactToolResult(event, sid)
    condenseToolResult(event)
  } catch {
    // Never break
  }
}

function short(e: unknown): string {
  const s = e instanceof Error ? e.message : String(e)
  return s.length > 160 ? `${s.slice(0, 160)}…` : s
}

/** Async subprocess helper: never blocks the opencode server's event loop. */
async function run(cmd: string[], env?: Record<string, string>,
                   budgetMs = 30000): Promise<{ ok: boolean; text: string; err: string }> {
  try {
    const proc = Bun.spawn(cmd, {
      // Trusted cwd only: project directories must be passed via `--root`,
      // never on Python's sys.path (a repo `harness/` package would run).
      cwd: "/",
      stdout: "pipe",
      // stderr is a separate field, never merged into `text`: callers parse
      // JSON from stdout, while `manage` needs the CLI's reason on failure.
      stderr: "pipe",
      ...(env ? { env: { ...process.env, ...env } } : {}),
    })
    const kill = () => {
      try { proc.kill(9) } catch { /* already gone */ }
    }
    const timer = setTimeout(kill, Math.max(1, budgetMs))
    try {
      const [outRes, errRes, code] = await Promise.all([
        readPipeCapped(proc.stdout, kill),
        readPipeCapped(proc.stderr, kill),
        proc.exited,
      ])
      return { ok: code === 0, text: outRes.text, err: errRes.text }
    } finally {
      clearTimeout(timer)
    }
  } catch (e) {
    return { ok: false, text: "", err: short(e) }
  }
}

/**
 * Like run(), with a budget: the child is killed after `budgetMs` so a
 * shell-out (the panel probes models and may re-sync) can never wedge the
 * tool call. stdout up to the kill is still returned.
 */
async function runBudget(cmd: string[], budgetMs: number, feed?: string,
                         env?: Record<string, string>): Promise<{ ok: boolean; text: string }> {
  const proc = Bun.spawn(cmd, {
    cwd: "/",
    stdout: "pipe",
    stderr: "ignore",
    ...(feed === undefined ? {} : { stdin: "pipe" }),
    ...(env ? { env: { ...process.env, ...env } } : {}),
  })
  const kill = () => {
    try { proc.kill(9) } catch { /* already gone */ }
  }
  const timer = setTimeout(kill, budgetMs)
  const feedDone = feed === undefined ? Promise.resolve() : (async () => {
    try {
      proc.stdin.write(feed)
      await proc.stdin.end()
    } catch {
      /* the child closed stdin early; its exit code still tells the story */
    }
  })()
  try {
    const [outRes, code] = await Promise.all([
      readPipeCapped(proc.stdout, kill),
      proc.exited,
      feedDone,
    ])
    return { ok: code === 0, text: outRes.text }
  } catch {
    return { ok: false, text: "" }
  } finally {
    clearTimeout(timer)
  }
}

/**
 * Python interpreter that can import harness. The one-line installer puts the
 * package in ~/.harness/venv, where the system `python3` cannot see it; probing
 * bare `python3` also fails under an isolated HOME. Resolve once per process:
 * explicit HARNESS_PYTHON, the interpreter behind the `harness` CLI on PATH,
 * an explicit HARNESS_VENV, the installer venv, then python3. Callers keep
 * `-P` and cwd `/` so only the installed package is imported. Exported for tests.
 */
let HARNESS_PYTHON: Promise<string> | null = null

async function harnessPythonCandidates(): Promise<string[]> {
  const out: string[] = []
  const override = String(process.env.HARNESS_PYTHON ?? "").trim()
  if (override) out.push(override)
  try {
    const exe = (globalThis as any)?.Bun?.which?.("harness")
    if (exe) {
      const fs = await import("node:fs")
      const head = String(fs.readFileSync(exe, "utf8")).split("\n", 1)[0] ?? ""
      const m = /^#!\s*(\S+)/.exec(head)
      if (m && /python/i.test(m[1])) out.push(m[1])
    }
  } catch {
    /* not a script or unreadable: try the next candidate */
  }
  const venv = String(process.env.HARNESS_VENV ?? "").trim()
  if (venv) out.push(`${venv.replace(/\/+$/, "")}/bin/python`)
  const home = process.env.HOME ?? ""
  if (home) out.push(`${home}/.harness/venv/bin/python`)
  out.push("python3")
  return [...new Set(out)]
}

export function harnessPython(): Promise<string> {
  if (!HARNESS_PYTHON) {
    HARNESS_PYTHON = (async () => {
      for (const py of await harnessPythonCandidates()) {
        const probe = await run([py, "-P", "-c", "import harness"], undefined, 5000)
        if (probe.ok) return py
      }
      return "python3"
    })()
  }
  return HARNESS_PYTHON
}

/**
 * `ctx.skill.list()` returns the raw server response, whose shape differs
 * between versions (`SkillInfo[]`, `{data: [...]}`, `{skills: [...]}`).
 * Normalize whatever comes back into an array.
 */
function asSkills(listed: any): Rec[] {
  const candidates = [listed, listed?.data, listed?.skills, listed?.items]
  for (const c of candidates) {
    if (Array.isArray(c)) return c
    for (const inner of [c?.data, c?.skills, c?.items]) if (Array.isArray(inner)) return inner
  }
  return []
}

/** One-line description for the skill listing: collapse whitespace, never cut mid-word. */
function shortenDesc(value: unknown): string {
  const d = String(value ?? "").replace(/\s+/g, " ").trim()
  if (d.length <= 240) return d
  const cut = d.slice(0, 240)
  const space = cut.lastIndexOf(" ")
  return `${(space > 120 ? cut.slice(0, space) : cut).trimEnd()}…`
}

const SKILL_BLOCK_HEAD = new Set([">", "|", ">-", ">+", "|-", "|+"])

/**
 * Frontmatter keys -> scalars, one level deep, with YAML block scalars folded.
 *
 * A skill written as `description: >-` used to be indexed with the literal
 * value ">-" — it listed and matched as gibberish. Indented continuation lines
 * belong to the key above them, and a matching pair of quotes is stripped, the
 * same rules as `_frontmatter()` in harness/skills.py. Exported for the node
 * tests so behaviour, not just presence, is pinned.
 */
export function skillFrontmatter(text: string): Rec {
  const fm: Rec = {}
  const m = String(text ?? "").match(/^---\s*\n([\s\S]*?)\n---/)
  let key = ""
  let parts: string[] = []
  const flush = () => {
    if (!key) return
    let value = parts.join(" ").replace(/\s+/g, " ").trim()
    const q = value[0]
    if ((q === '"' || q === "'") && value.length >= 2 && value.at(-1) === q) {
      value = value.slice(1, -1)
    }
    fm[key] = value
    key = ""
    parts = []
  }
  for (const raw of (m?.[1] ?? "").split("\n")) {
    const line = raw.trim()
    if (key && (raw.startsWith(" ") || raw.startsWith("\t") || SKILL_BLOCK_HEAD.has(line))) {
      if (!SKILL_BLOCK_HEAD.has(line)) parts.push(line)
      continue
    }
    flush()
    if (!line || line.startsWith("#")) continue
    const i = line.indexOf(":")
    if (i <= 0) continue
    key = line.slice(0, i).trim()
    const v = line.slice(i + 1).trim()
    parts = SKILL_BLOCK_HEAD.has(v) ? [] : (v ? [v] : [])
  }
  flush()
  return fm
}

/** Directories that may hold bundled harness skills, best first: explicit
 * override, then the project overlay, then package data, then global. */
let SKILL_ROOTS_CACHE: { key: string; roots: string[] } | null = null

async function skillRoots(projectDir?: string): Promise<string[]> {
  // The host's own directories (`<project>/.opencode/skills`, imported packs)
  // are included so the fallback list sees exactly what opencode advertises.
  // Harness' private overlay stays first: a project can shadow one skill
  // without forking the pack.
  //
  // Memoized per project: resolving the package data path spawned a Python
  // interpreter on every seed/fallback call (~100ms+). The root LIST is stable
  // for a session; pack imports add files under an existing root, not a new one.
  const cacheKey = projectDir ?? ""
  if (SKILL_ROOTS_CACHE?.key === cacheKey) return SKILL_ROOTS_CACHE.roots
  const roots: string[] = []
  const home = process.env.HOME ?? ""
  const cfg = process.env.XDG_CONFIG_HOME || (home ? `${home}/.config` : "")
  if (process.env.HARNESS_SKILLS_DIR) roots.push(process.env.HARNESS_SKILLS_DIR)
  if (projectDir) {
    roots.push(`${projectDir}/.opencode/harness/skills`)
    roots.push(`${projectDir}/.opencode/skills`)
  }
  const py = await run([
    await harnessPython(), "-P", "-c",
    "import harness,os; print(os.path.join(os.path.dirname(harness.__file__),'data','skills'))",
  ])
  if (py.ok && py.text.trim()) roots.push(py.text.trim())
  if (cfg) roots.push(`${cfg}/opencode/skills`)
  if (home) roots.push(`${home}/.harness/skills`)
  const out = [...new Set(roots.filter((r) => r && r.length > 1))]
  SKILL_ROOTS_CACHE = { key: cacheKey, roots: out }
  return out
}

/**
 * A skill-relative file path, or "" when it escapes the skill directory.
 *
 * The old check was `target.startsWith(base)`, which accepted the SIBLING
 * `/a/b/skill-evil` for base `/a/b/skill`. Normalizing segments and rejecting
 * `..`/absolute paths is the actual boundary.
 */
export function skillTargetPath(base: string, subpath: string): string {
  const raw = String(subpath ?? "").replace(/\\/g, "/")
  const root = String(base ?? "").replace(/[\\/]+$/, "")
  if (!root || !raw.trim() || raw.startsWith("/") || /^[A-Za-z]:/.test(raw)) return ""
  const parts: string[] = []
  for (const part of raw.split("/")) {
    if (!part || part === ".") continue
    if (part === "..") {
      if (!parts.length) return ""
      parts.pop()
      continue
    }
    parts.push(part)
  }
  return parts.length ? `${root}/${parts.join("/")}` : ""
}

/**
 * Resolve a skill-relative target through symlinks and require it to stay
 * inside the resolved skill base (B5; parity with skills.view() in
 * harness/skills.py). Returns the real path, or "" on any escape/error.
 */
export async function skillRealTarget(base: string, target: string): Promise<string> {
  try {
    const fs = await import("node:fs/promises")
    const path = await import("node:path")
    const realBase = await fs.realpath(base)
    const realTarget = await fs.realpath(target)
    if (realTarget === realBase) return realTarget
    const rel = path.relative(realBase, realTarget)
    if (!rel || rel === ".." || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) return ""
    return realTarget
  } catch {
    return ""
  }
}

/**
 * Rank skills for a task by name/description overlap (parity with
 * skills.match() in harness/skills.py). The host already advertises every
 * description, so this is for the moment the list is long enough to skim
 * badly: a name hit is worth more than a description hit, and a skill below
 * `minScore` is never dressed up as relevant.
 */
const SKILL_STOP = new Set([
  "the", "and", "for", "with", "use", "when", "this", "that", "from", "into",
  "your", "you", "our", "are", "was", "were", "has", "have", "had", "not",
  "but", "can", "will", "would", "should", "could", "any", "all", "out",
  "its", "it", "is", "of", "to", "in", "on", "at", "as", "by", "or", "an",
  "a", "be", "do", "does", "did", "how", "what", "which", "who", "why",
])
/** Crude suffix fold so "failing tests" can hit "fix"/"test" (parity with
 * _stem() in harness/skills.py — the same four rules and length floor). */
function skillStem(w: string): string {
  if (w.endsWith("ing") && w.length > 5) return w.slice(0, -3)
  if (w.endsWith("ed") && w.length > 4) return w.slice(0, -2)
  if (w.endsWith("s") && !w.endsWith("ss") && w.length > 3) return w.slice(0, -1)
  return w
}
function skillTerms(text: unknown): Set<string> {
  const out = new Set<string>()
  for (const w of String(text ?? "").toLowerCase().split(/[^a-z0-9]+/)) {
    if (w.length > 2 && !SKILL_STOP.has(w)) out.add(skillStem(w))
  }
  return out
}
/**
 * Ranked skills first, then the rest once each — matched by ID, not by object
 * identity. matchSkills returns spread copies, so `ranked.includes(item)` was
 * always false and every matched skill was listed twice (◆ row + - row).
 */
export function orderSkills(items: Rec[], ranked: Rec[]): Rec[] {
  const ids = new Set(ranked.map((s) => String(s?.id ?? s?.name ?? "")))
  return ranked.length
    ? [...ranked, ...items.filter((s) => !ids.has(String(s?.id ?? s?.name ?? "")))]
    : items
}

/**
 * One identity per skill, with the `harness-` namespace stripped: the plugin
 * registered a seed as `harness-<name>` and checked only for that exact id, so
 * every skill the host already advertised from its own directory was listed
 * twice (`ponytail` and `harness-ponytail`).
 */
export function skillKey(skill: Rec): string {
  const id = String(skill?.id ?? "").trim().replace(/^harness-/, "")
  return (id || String(skill?.name ?? "").trim()).toLowerCase()
}

/**
 * One row per skill, host row first: the unprefixed `x` wins over
 * `harness-x` even when the seed was listed first, so the id a model copies
 * is the one the host itself resolves.
 */
export function dedupeSkills(items: Rec[]): Rec[] {
  const out: Rec[] = []
  const at = new Map<string, number>()
  for (const s of items) {
    const key = skillKey(s)
    if (!key) {
      out.push(s)
      continue
    }
    const i = at.get(key)
    if (i === undefined) {
      at.set(key, out.length)
      out.push(s)
      continue
    }
    if (/^harness-/.test(String(out[i]?.id ?? "")) && !/^harness-/.test(String(s?.id ?? ""))) out[i] = s
  }
  return out
}

function matchSkills(items: Rec[], query: string, limit = 3, minScore = 2): Rec[] {
  const q = skillTerms(query)
  if (!q.size) return []
  const scored: Rec[] = []
  for (const s of items) {
    const name = skillTerms(s?.name ?? s?.id ?? "")
    const desc = skillTerms(s?.description ?? "")
    const hits = [...q].filter((w) => name.has(w) || desc.has(w)).sort()
    const named = [...q].some((w) => name.has(w))
    const score = hits.length + (named ? 2 : 0)
    if (score >= minScore) scored.push({ ...s, score, why: hits.slice(0, 4) })
  }
  scored.sort((a, b) => Number(b.score) - Number(a.score) || String(a.name ?? "").localeCompare(String(b.name ?? "")))
  return scored.slice(0, limit)
}

/**
 * Format the models_status JSON into <=15 text lines: counts + sync age,
 * strong free models, provider quota, warnings. Pure so the node tests can
 * pin it.
 */
export function modelsStatusLines(status: Rec): string {
  if (!status || typeof status !== "object") return "models_status: empty response"
  const lines: string[] = []
  const counts = status.counts || {}
  const sync = status.sync || {}
  const recent = status.recent || []
  const providers = status.providers || []
  const warnings = status.warnings || []

  // Line 1: counts + sync age
  const ageSec = typeof sync.age_s === "number" ? sync.age_s : 0
  const ageStr = ageSec < 60 ? `${ageSec}s` : ageSec < 3600 ? `${Math.round(ageSec / 60)}m` : `${Math.round(ageSec / 3600)}h`
  const staleMark = sync.stale ? " (stale)" : ""
  const errorMark = sync.last_error ? ` last_error="${String(sync.last_error).slice(0, 60)}"` : ""
  lines.push(
    `models: ${counts.available ?? 0} available, ${counts.free ?? 0} free, ${counts.strong_free ?? 0} strong-free | sync ${ageStr} ago${staleMark}${errorMark}`
  )

  // Strong free models (up to 3)
  const strongFree = recent
    .filter((r: Rec) => r.free && r.tier === "strong")
    .slice(0, 3)
  if (strongFree.length) {
    lines.push("strong-free: " + strongFree.map((r: Rec) => String(r.model)).join(", "))
  }

  // Provider quota lines (up to 3)
  const quotaLines = providers
    .filter((p: Rec) => p.quota && (p.quota.exhausted || (p.quota.remaining_day !== null && p.quota.remaining_day !== undefined && p.quota.remaining_day <= 10)))
    .slice(0, 3)
  for (const p of quotaLines) {
    const q = p.quota
    const rem = q.remaining_day !== null && q.remaining_day !== undefined ? ` ${q.remaining_day} left today` : ""
    lines.push(`quota ${p.provider}:${rem}${q.note ? ` (${q.note})` : ""}`)
  }

  // Warnings (up to remaining lines, max 15 total)
  const maxLines = 15
  const remaining = maxLines - lines.length
  if (warnings.length && remaining > 0) {
    lines.push(...warnings.slice(0, remaining).map((w: any) => `warning: ${String(w).slice(0, 120)}`))
  }

  return lines.join("\n")
}

/**
 * Autosync gate: true at most once per session id (Set capped at 200,
 * evict oldest), no session id => at most once per 5 minutes.
 * Pure so the node tests can pin it.
 */
export function autosyncGate(
  sessionID: string | undefined,
  state: { sessions: Set<string>; lastNoSession: number },
  now: number,
  ttlMs: number
): boolean {
  if (sessionID) {
    if (state.sessions.has(sessionID)) return false
    if (state.sessions.size >= 200) {
      const oldest = state.sessions.values().next().value
      if (oldest !== undefined) state.sessions.delete(oldest)
    }
    state.sessions.add(sessionID)
    return true
  }
  if (state.lastNoSession !== 0 && now - state.lastNoSession < ttlMs) return false
  state.lastNoSession = now
  return true
}

const AUTOSYNC_TTL_MS = 5 * 60 * 1000
const AUTOSYNC_STATE = { sessions: new Set<string>(), lastNoSession: 0 }

/**
 * Fire-and-forget model cache refresh for this session: sync (only when the
 * cache is stale/errored) then ingest usage. Never awaited by a hook and never
 * allowed to throw; the gate keeps it to once per session id.
 */
function kickAutosync(directory: string, sessionID: string): void {
  try {
    if (!autosyncGate(sessionID || undefined, AUTOSYNC_STATE, Date.now(), AUTOSYNC_TTL_MS)) return
    void (async () => {
      const base = [await harnessPython(), "-P", "-m", "harness", "--root", directory]
      await runBudget([...base, "models", "sync", "--auto"], 60000)
      await runBudget([...base, "usage", "ingest", "--quiet"], 60000)
    })().catch(() => {})
  } catch {
    /* a model cache refresh must never break a turn */
  }
}

/** POSIX single-quote a shell word (keeps safe words readable). */
export function shellQuote(value: string): string {
  const s = String(value ?? "")
  if (s === "") return "''"
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(s)) return s
  return "'" + s.replace(/'/g, "'\\''") + "'"
}

const AUTOSYNC_AUTOMATION_NAME = "harness-autosync"
const AUTOSYNC_EVERY = "5 minutes"
const AUTOSYNC_TIMEOUT = "2 minutes"

/**
 * Native opencode v2.6.7+ automation spec: one shell action every five minutes
 * running the same refresh kickAutosync used, bounded by the native timeout.
 */
export function autosyncAutomation(directory: string, python = "python3"): Rec {
  const base = `${shellQuote(python)} -P -m harness --root ${shellQuote(directory)}`
  return {
    directory,
    name: AUTOSYNC_AUTOMATION_NAME,
    trigger: { type: "every", every: AUTOSYNC_EVERY },
    action: {
      type: "shell",
      command: `${base} models sync --auto; ${base} usage ingest --quiet`,
    },
    timeout: AUTOSYNC_TIMEOUT,
  }
}

/**
 * Decide what setup must do with the project's existing automations:
 * - absent -> create one
 * - matching or user-paused/done -> leave untouched
 * - stale ACTIVE harness automation -> delete it and recreate
 */
export function automationReconcile(
  existing: Rec[] | null | undefined,
  spec: Rec
): { action: "none" | "create" | "recreate"; deleteIds: string[] } {
  const list = Array.isArray(existing) ? existing : []
  const wantTrigger = spec?.trigger ?? {}
  const wantAction = spec?.action ?? {}
  const matches = (a: Rec): boolean => {
    const trigger = a?.trigger ?? {}
    const action = a?.action ?? {}
    return (
      String(trigger.type ?? "") === String(wantTrigger.type ?? "") &&
      String(trigger.every ?? "") === String(wantTrigger.every ?? "") &&
      String(action.type ?? "") === String(wantAction.type ?? "") &&
      String(action.command ?? "") === String(wantAction.command ?? "") &&
      String(a?.timeout ?? "") === String(spec?.timeout ?? "")
    )
  }
  const name = String(spec?.name ?? AUTOSYNC_AUTOMATION_NAME)
  const ours = list.filter((a) => a && String(a.name ?? "") === name)
  if (!ours.length) return { action: "create", deleteIds: [] }
  if (ours.some(matches)) return { action: "none", deleteIds: [] }
  const staleActive = ours.filter((a) => String(a?.status ?? "") === "active")
  const ids = staleActive.map((a) => String(a?.id ?? "")).filter(Boolean)
  if (ids.length) return { action: "recreate", deleteIds: ids }
  return { action: "none", deleteIds: [] }
}

function asAutomations(listed: any): Rec[] {
  for (const c of [listed, listed?.data, listed?.items, listed?.automations]) {
    if (Array.isArray(c)) return c
    for (const inner of [c?.data, c?.items, c?.automations]) {
      if (Array.isArray(inner)) return inner
    }
  }
  return []
}

async function automationsDisabled(ctx: Rec): Promise<boolean> {
  try {
    if (ctx?.options && typeof ctx.options === "object" && ctx.options.automations === false) return true
    const cfg = ctx?.config
    if (!cfg) return false
    const got = typeof cfg.get === "function" ? await cfg.get() : cfg
    if (!got || typeof got !== "object") return false
    if (got.automations === false) return true
    if (got.data && typeof got.data === "object" && got.data.automations === false) return true
    if (got.info && typeof got.info === "object" && got.info.automations === false) return true
    return false
  } catch {
    return false
  }
}

/**
 * Reconcile the plugin-owned `harness-autosync` automation through the native
 * experimental.automation API. Failures are logged and never trigger the old
 * context-hook fallback (the native API is present, so the host owns the timer).
 */
async function ensureNativeAutomations(ctx: Rec, directory: string, log: (m: string) => void): Promise<void> {
  try {
    if (await automationsDisabled(ctx)) {
      log("native autosync disabled (automations: false); context-hook fallback stays off")
      return
    }
    const api = ctx.experimental.automation
    const existing = asAutomations(await api.list({ directory }))
    const spec = autosyncAutomation(directory, await harnessPython())
    const plan = automationReconcile(existing, spec)
    if (plan.action === "none") return
    if (plan.action === "recreate") {
      for (const id of plan.deleteIds) {
        await api.delete({ automationID: id })
      }
    }
    await api.create(spec)
    log(`native autosync ${plan.action === "recreate" ? "recreated" : "created"} (${AUTOSYNC_AUTOMATION_NAME})`)
  } catch (e) {
    log(`native autosync setup failed: ${short(e)}`)
  }
}

/**
 * The automatic half of skill routing. The host advertises every skill's
 * description at every model step, but a few pack imports push that list past
 * the point where a model skims it — and a skill that is never loaded may as
 * well be absent. This is the lightest lever a plugin gets: one system line
 * naming the skills whose name/description overlap the user's own message.
 *
 * Deliberate limits: nothing is force-loaded (the line says to load at most
 * one, and only if it fits), a message that already names one of the matches
 * is left alone, the same message is never nudged twice, and
 * `skills.nudge: false` in <project>/.opencode/harness.jsonc turns the whole
 * thing off. It can only fire from the session "context" hook — the only
 * plugin-visible point that both sees the user's text and can still add a
 * system line before generation.
 */
/** One line at session start when the loaded plugin is not this build. */
const STALE_GATE_MARK = "[harness] installed plugin is stale"
/** sessionIDs already told; a session must not get the line twice. */
const installGateSeen = new Set<string>()
interface InstallGateEntry {
  at: number
  ok: boolean
  promise: Promise<string>
}
/** Per-project verdict cache: a process may run setup for several directories,
 * so one global promise would reuse the first project's verdict everywhere. */
const installGateChecks = new Map<string, InstallGateEntry>()
/** Valid answers stay cached briefly; empty/error answers retry much sooner. */
const INSTALL_GATE_TTL_MS = 60_000
const INSTALL_GATE_RETRY_MS = 5_000

/** Format a `plugin status --json` payload as the one gate line. */
function staleInstallLine(status: Rec): string {
  if (!status || status.ok) return ""
  const msg = String(status.status ?? "").trim()
  if (!msg || !/STALE|legacy|missing \(run:/i.test(msg)) return ""
  const why = msg.replace(/\s*[;—]\s*re-run:\s+harness plugin install\s*$/i, "").replace(/\.$/, "")
  return `${STALE_GATE_MARK}: ${why}. Re-run \`harness plugin install\`, then restart opencode.`
}

/**
 * Check once per directory (with a TTL): the plugin opencode loaded is the
 * installed copy, so its bytes cannot change mid-process; a stale install only
 * clears on a restart anyway. Empty/error answers are not cached permanently,
 * so a transient python failure retries. Never throws, never runs per turn.
 */
function installGateLine(directory: string): Promise<string> {
  const key = String(directory ?? "")
  const now = Date.now()
  const hit = installGateChecks.get(key)
  if (hit && now - hit.at < (hit.ok ? INSTALL_GATE_TTL_MS : INSTALL_GATE_RETRY_MS)) {
    return hit.promise
  }
  const entry: InstallGateEntry = { at: now, ok: false, promise: Promise.resolve("") }
  entry.promise = (async () => {
    try {
      // `plugin status` exits non-zero when stale, so judge the stdout, not res.ok.
      const res = await run([await harnessPython(), "-P", "-m", "harness", "--root", directory,
                             "plugin", "status", "--json"], undefined, 5000)
      const text = res.text.trim()
      if (!text) {
        entry.ok = false
        return ""
      }
      const line = staleInstallLine(JSON.parse(text))
      entry.ok = true
      return line
    } catch {
      entry.ok = false
      return ""
    }
  })()
  installGateChecks.delete(key)
  installGateChecks.set(key, entry)
  if (installGateChecks.size > 50) {
    const oldest = installGateChecks.keys().next().value
    if (oldest !== undefined && oldest !== key) installGateChecks.delete(oldest)
  }
  return entry.promise
}

const NUDGE_MARK = "Harness skills"
const NUDGE_LIMIT = 2
const NUDGE_MIN_LEN = 12
const SKILL_NUDGE_KEEP = 50
/** sessionID -> normalized text of the last message nudged for. */
const skillNudged = new Map<string, string>()

/** Newest user message text, tolerating both message shapes. */
function lastUserText(messages: any): string {
  if (!Array.isArray(messages)) return ""
  for (let i = messages.length - 1; i >= 0; i--) {
    const m: Rec = messages[i]
    const role = String(m?.role ?? m?.info?.role ?? "")
    if (role !== "user") continue
    const t = memMessageText(m).trim()
    if (t) return t
  }
  return ""
}

/** The nudge line for `text`, or "" when nothing scores. Pure: tested under node. */
function skillNudgeLine(items: Rec[], text: string): string {
  const msg = String(text ?? "").trim()
  if (msg.length < NUDGE_MIN_LEN) return ""
  const ranked = matchSkills(items, msg, NUDGE_LIMIT)
  if (!ranked.length) return ""
  const ids = ranked.map((s: Rec) => String(s.id ?? s.name ?? ""))
  // The user/model already chose a match ("@test-driven-development", or an
  // id in the sentence): naming it back is noise, not help.
  const low = msg.toLowerCase()
  if (ids.some((id) => id && low.includes(id.toLowerCase()))) return ""
  const why = Array.isArray(ranked[0]?.why) ? ranked[0].why.slice(0, 3).join(", ") : ""
  return `${NUDGE_MARK}: likely for this task — ${ids.join(", ")}${why ? ` (${why})` : ""}. ` +
    "Load at most one with skill_view if it fits the task; skip it if it does not."
}

/** Push the nudge line for this generation's user message. Best-effort, never throws. */
async function nudgeSkills(ctx: Rec, directory: string, sessionID: string, messages: any, event: Rec): Promise<void> {
  if (!sessionID || !Array.isArray(event?.system)) return
  const cfg = await memoryConfig(directory)
  if (!cfg.skillNudge) return
  const text = lastUserText(messages)
  if (text.length < NUDGE_MIN_LEN) return
  const key = memNormalize(text).slice(0, 600)
  // Remember even when nothing matched: a mid-turn step must not re-score the
  // same message (context fires before every generation, tool calls included).
  if (!key || skillNudged.get(sessionID) === key) return
  skillNudged.set(sessionID, key)
  if (skillNudged.size > SKILL_NUDGE_KEEP) skillNudged.delete(String(skillNudged.keys().next().value))
  let items: Rec[] = []
  try {
    items = asSkills(await ctx?.skill?.list?.())
  } catch {
    items = []
  }
  if (!items.length) items = await seedSkills(directory)
  const line = skillNudgeLine(dedupeSkills(items), text)
  if (!line) return
  event.system.push({ type: "text", text: line })
  // Same logging rule as every other hook here: a silent nudge would be
  // unverifiable in a live session (the line itself never appears in the
  // transcript), so one line goes to the host log.
  console.error(`[harness] ${NUDGE_MARK.toLowerCase()} nudge: ${line}`)
}

/**
 * Bundled skills in opencode's shape: {id, name, description, path, content}.
 * Seeds live at `<root>/<category>/<skill>/SKILL.md` (see harness/skills.py),
 * so glob two levels down.
 */
async function seedSkills(projectDir?: string): Promise<Rec[]> {
  const out: Rec[] = []
  const seen = new Set<string>()
  const { join, basename, dirname } = await import("node:path")
  for (const root of await skillRoots(projectDir)) {
    const rels: string[] = []
    try {
      const glob = new Bun.Glob("**/SKILL.md")
      for await (const rel of glob.scan({ cwd: root, absolute: false })) rels.push(rel)
    } catch {
      continue // missing/unreadable root
    }
    for (const rel of rels.slice(0, 200)) {
      try {
        const full = join(root, rel)
        const text = await Bun.file(full).text()
        const fm = skillFrontmatter(text)
        const name = fm.name || basename(dirname(full))
        if (seen.has(name)) continue
        seen.add(name)
        out.push({
          id: `harness-${name}`,
          name,
          description: (fm.description || "Harness skill").slice(0, 500),
          path: full,
          content: text,
        })
      } catch {
        /* skip unreadable seed */
      }
    }
  }
  return out
}

/**
 * Read a skill body (SKILL.md or a references/ file) by id or name.
 *
 * Never throws: built-in skills report a virtual path (`/builtin/opencode.md`)
 * that is not a real file — their body only exists in the inline `content`
 * field. A missing file must come back as readable text, not a raw ENOENT that
 * surfaces to the model as a broken tool call.
 */
async function readSkill(skill: Rec, subpath?: string): Promise<string> {
  const label = String(skill.id ?? skill.name ?? "skill")
  const inline = typeof skill.content === "string" ? skill.content : ""
  const skillPath = String(skill.path ?? "")

  const readFile = async (file: string): Promise<string | null> => {
    try {
      if (!(await Bun.file(file).exists())) return null
      const text = await Bun.file(file).text()
      if (text.length <= MAX_SKILL_CHARS) return text
      return `${text.slice(0, MAX_SKILL_CHARS)}\n\n[harness: truncated at ${MAX_SKILL_CHARS} chars — read ${file} for the rest]`
    } catch {
      return null
    }
  }

  if (subpath) {
    const { dirname } = await import("node:path")
    if (!skillPath) return `not found: ${subpath} (the ${label} skill has no directory to read from)`
    const base = dirname(skillPath)
    const target = skillTargetPath(base, subpath)
    if (!target) return `cannot read ${subpath}: path escapes the ${label} skill directory`
    // A missing lexical target (including a virtual builtin path) is simply
    // "not found"; an existing target must still resolve inside the real base
    // after symlinks (B5). Never fall back to reading the unresolved target.
    if (!(await Bun.file(target).exists())) {
      return `not found: ${subpath} (the ${label} skill has no such file under ${base})`
    }
    const real = await skillRealTarget(base, target)
    if (!real) return `cannot read ${subpath}: path escapes the ${label} skill directory`
    const text = await readFile(real)
    if (text !== null) return text
    return `not found: ${subpath} (the ${label} skill has no such file under ${base})`
  }

  if (skillPath && (await Bun.file(skillPath).exists())) {
    const { dirname } = await import("node:path")
    const real = await skillRealTarget(dirname(skillPath), skillPath)
    if (!real) return `skill body unavailable for ${label} (path escapes the ${label} skill directory)`
    const text = await readFile(real)
    if (text !== null) return text
  }
  if (inline) return inline.slice(0, MAX_SKILL_CHARS)
  return `skill body unavailable for ${label} (no readable path: ${skillPath || "none"})`
}

// Project-local only: a $HOME probe here recalled a different project's facts
// (state_dir() in harness/paths.py is always <root>/.opencode/harness).
function stateDir(projectDir: string): string {
  return `${projectDir}/.opencode/harness`
}

function stateDb(projectDir: string): string {
  return `${projectDir}/.opencode/harness/sessions.db`
}

// Unique temp names per write (pid + counter) and a per-target promise queue:
// concurrent skill_view/risk/compaction updates in this process serialize their
// read-merge-write instead of racing on one shared `.tmp` filename. Cross-
// process writers are still last-writer-wins (no interprocess lock); unique tmp
// names at least prevent torn JSON.
const UI_STATE_QUEUE = new Map<string, Promise<void>>()
let uiStateTmpSeq = 0

async function writeUiState(projectDir: string, update: Rec): Promise<void> {
  let target = ""
  try {
    const pathMod = await import("node:path")
    target = pathMod.join(projectDir, ".opencode", "harness", "ui-state.json")
  } catch {
    return
  }
  const prev = UI_STATE_QUEUE.get(target) ?? Promise.resolve()
  const run = prev.catch(() => {}).then(async () => {
    try {
      const fs = await import("node:fs/promises")
      const pathMod = await import("node:path")
      const dir = pathMod.dirname(target)
      let current: Rec = {}
      try {
        current = JSON.parse(await fs.readFile(target, "utf8"))
      } catch {
        current = {}
      }
      const next = { ...current, ...update }
      const tmp = `${target}.${process.pid}.${++uiStateTmpSeq}.tmp`
      await fs.mkdir(dir, { recursive: true })
      await fs.writeFile(tmp, JSON.stringify(next, null, 2))
      await fs.rename(tmp, target)
    } catch {
      /* the panel must survive any UI-state write failure */
    }
  })
  UI_STATE_QUEUE.set(target, run)
  try {
    await run
  } finally {
    if (UI_STATE_QUEUE.get(target) === run) UI_STATE_QUEUE.delete(target)
  }
}

/**
 * Escape a raw term for a LIKE pattern: `%`, `_` and `\` in the query must
 * match literally, never act as wildcards.
 */
function escapeLike(term: string): string {
  return String(term ?? "").replace(/[\\%_]/g, (c) => `\\${c}`)
}

/** How many fact rows to pull as CANDIDATES before relevance/needle order
 *  picks the few that ride along. A row is ~200 chars, so this is bounded and
 *  tiny next to the cap memSaveFact enforces on the table itself. */
const FACT_CANDIDATES = 50
/** One rendered fact line — the shape both the brief and recall have always
 *  printed, unchanged: a bullet, the source, the (truncated) text. */
const factLine = (r: Rec) => `- [${r.source}] ${String(r.text).slice(0, 200)}`

/**
 * The needle classes a fact earns its context slot with (claude-mem's needle
 * types): a decision, a bugfix/root cause, a blocker, a security alert. Their
 * README rule is "only these are appended to context" — the rest is progress
 * chatter, valuable in MEMORY.md, noise in a prompt. `sensitive` is absent by
 * construction: memSaveFact refuses secrets, so no stored fact can carry one.
 * Deliberately narrower than MEM_MARKERS (which also carries "verified"/"next
 * step"/"todo:" — exactly the status-report chatter this demotes).
 */
const MEM_NEEDLE =
  /\b(decision|decided|root cause|bug|blocker|blocked|blocking|fix|fixes|fixed|regression|security|vulnerab\w*|exploit\w*|leak\w*|secret|credential|breach|done|verified|success)\b/i

const isNeedle = (r: Rec): boolean =>
  MEM_NEEDLE.test(String(r?.text ?? "")) || String(r?.source ?? "") === "done"

/**
 * THE fact selection, shared by the compaction brief and memory_recall so the
 * two can never disagree about which facts matter. Two orderings, both applied
 * in SQL-free JS on the newest-first rows the query returns:
 *   needles first — a decision/root cause/blocker/security fact outranks a
 *     generic "verified the suite" note of any age (C2);
 *   relevance first (search only) — distinct query terms present in the row,
 *     recency merely the tiebreak (C3).
 * Recency WITHIN each group is untouched, so a query with nothing to rank by
 * still reads newest-first exactly as before.
 */
function rankFacts(rows: any[], patterns: string[] = []): any[] {
  const needles = rows.filter(isNeedle)
  const rest = rows.filter((r) => !isNeedle(r))
  if (patterns.length) {
    // Term-overlap: how many DISTINCT query terms the row actually contains.
    // `facts` has no FTS rank of its own, so this is the cheap candidate pass
    // claude-mem's SearchManager does — a LIKE hit only says the row is a
    // candidate; the score says which one the query meant.
    const score = (r: Rec) => {
      const low = String(r?.text ?? "").toLowerCase()
      return patterns.reduce((n: number, p: string) => n + (low.includes(p.toLowerCase()) ? 1 : 0), 0)
    }
    // score DESC, recency as the tiebreak. The rows arrive `ORDER BY id DESC`
    // and Array#sort is stable (ES2019), so equal scores keep id DESC without
    // the query having to hand us the id column.
    const sourceWeight = (r: Rec) => {
      const s = String(r?.source ?? "")
      if (s === "done") return 0
      if (s === "decision") return 1
      if (s === "blocked") return 2
      if (s === "error") return 3
      if (s === "progress") return 4
      return 5
    }
    const byRelevance = (a: Rec, b: Rec) =>
      score(b) - score(a) || sourceWeight(a) - sourceWeight(b)
    needles.sort(byRelevance)
    rest.sort(byRelevance)
  }
  return [...needles, ...rest]
}

/**
 * Durable facts from the session DB, straight off disk.
 *
 * Two modes, and the distinction matters:
 *   search — only rows matching one of `patterns`. An empty pattern list means
 *     the query had no searchable terms, and we return NOTHING: answering an
 *     unrelated query with the newest handful of facts reads as recall but is
 *     just noise the model would cite. Ranking is by relevance (rankFacts).
 *   recent — the newest rows, regardless of text. Used for the compaction
 *     brief, where there is no query to match (a session id appears in no fact).
 */
async function facts(
  projectDir: string,
  patterns: string[] = [],
  limit = 5,
  mode: "search" | "recent" = "search",
): Promise<string[]> {
  if (mode === "search" && !patterns.length) return []
  const { Database } = await import("bun:sqlite").catch(() => ({}) as any)
  if (!Database) return []
  const hits: string[] = []
  const where = mode === "recent" ? "1=1" : patterns.map(() => "text LIKE ? ESCAPE '\\'").join(" OR ")
  const params = mode === "recent" ? [] : patterns.map((p) => `%${escapeLike(p)}%`)
  try {
    const dbPath = stateDb(projectDir)
    if (!(await Bun.file(dbPath).exists())) return []
    const db = new Database(dbPath, { readonly: true })
    try {
      // search ranks a WIDE candidate pool (rankFacts does the choosing);
      // recent has no ranking, so the limit is the answer.
      const take = mode === "search" ? FACT_CANDIDATES : limit
      const rows = db
        .query(`SELECT text, source FROM facts WHERE ${where} ORDER BY id DESC LIMIT ?`)
        .all(...params, take) as any[]
      for (const r of rankFacts(rows, mode === "search" ? patterns : []).slice(0, limit)) hits.push(factLine(r))
    } finally {
      db.close()
    }
  } catch {
    /* unreadable db */
  }
  return hits
}

/**
 * The project's TODO SPACE — the `todos` table the Python core keeps in
 * <project>/.opencode/harness/sessions.db.
 *
 * opencode 2.0.14 ships no todo tool at all, so a session's plan had nowhere to
 * live: the sidebar's Todo row could only ever read opencode's own `todo`
 * table, which no version past 2.0.13 writes. One space instead of a
 * tool-private copy — the model writes it through `todowrite`, the sidebar
 * reads the same table, and the compaction brief carries it across a
 * compaction. The list is ALSO written through to opencode's own `todo` table
 * (see mirrorOpencodeTodos) so opencode's own storage holds it too.
 */
const TODO_MARKS: Rec = { completed: "●", in_progress: "◐", cancelled: "✕", pending: "○" }
const todoLine = (r: Rec) => `${TODO_MARKS[String(r?.status)] ?? "○"} ${String(r?.text ?? "")}`

/** Open the todo space. `create` is false for reads: a read must not invent state. */
async function todoDb(projectDir: string, create = false): Promise<any> {
  const dbPath = stateDb(projectDir)
  try {
    const { Database } = await import("bun:sqlite").catch(() => ({}) as any)
    if (!Database) return null
    if (!create && !(await Bun.file(dbPath).exists())) return null
    if (create) {
      const { mkdirSync, chmodSync, openSync, closeSync } = await import("node:fs")
      const dir = `${projectDir}/.opencode/harness`
      mkdirSync(dir, { recursive: true, mode: 0o700 })
      try { chmodSync(dir, 0o700) } catch { /* best-effort on an existing dir */ }
      try {
        const fd = openSync(dbPath, "a", 0o600)
        closeSync(fd)
        chmodSync(dbPath, 0o600)
      } catch { /* best-effort before SQLite opens it */ }
    }
    const db = new Database(dbPath)
    db.run("PRAGMA busy_timeout=3000")
    try { db.run("PRAGMA journal_mode=WAL") } catch { /* keep the existing mode */ }
    try { db.run("PRAGMA synchronous=NORMAL") } catch { /* connection-local hint */ }
    if (create) {
      db.run(
        "CREATE TABLE IF NOT EXISTS todos(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, text TEXT, status TEXT, ts INTEGER)",
      )
      const { chmodSync } = await import("node:fs")
      for (const file of [dbPath, `${dbPath}-wal`, `${dbPath}-shm`]) {
        try { chmodSync(file, 0o600) } catch { /* sidecar not created */ }
      }
    }
    return db
  } catch {
    return null
  }
}

async function readTodos(projectDir: string, sessionID: string): Promise<Rec[]> {
  const db = await todoDb(projectDir)
  if (!db) return []
  try {
    return db.query("SELECT text, status FROM todos WHERE session = ? ORDER BY id").all(sessionID) as Rec[]
  } catch {
    return []
  } finally {
    db.close()
  }
}

/**
 * The compaction brief fits a MEASURED char budget, not a row count
 * (claude-mem's ContextBudget: measure the RENDERED text, because that is what
 * the hook actually prints). Two numbers:
 *   BRIEF_TARGET_CHARS — what a healthy brief aims for;
 *   BRIEF_HARD_CAP     — the ceiling that is never crossed. Past it the host
 *     hook's stdout gets turned into a stub, so more text is worth nothing: the
 *     whole point of the brief is that it survives the compaction.
 * Items are WHOLE lines. A fact cut mid-sentence reads as a claim the model
 * cannot check, so size pressure is paid for with give-ups, cheapest loss
 * first, in this fixed order:
 *   1. the oldest facts (a compaction summary still carries the recent ones),
 *   2. the open-todos block down to `open todos: N` (the plan's SIZE survives;
 *      its prose is the first thing the model can re-read from the todo tool),
 *   3. never anything mid-line.
 */
const BRIEF_TARGET_CHARS = 4000
const BRIEF_HARD_CAP = 10000
const TODO_BLOCK_MARK = "Open todos (harness todo space):"

/** Joined length of whole items, newlines included. */
const measured = (items: string[]): number => items.reduce((n, s) => n + s.length + 1, 0) - 1

/**
 * Assemble `head` + ranked fact lines + this session's open todo lines under
 * the budget above. Pure — it takes already-rendered items and returns text,
 * so the budget is testable without a DB. Kept outside compactionBrief() so
 * that helper keeps its single-open shape.
 */
function fitBrief(head: string, factItems: string[], todos: string[]): string {
  const items: string[] = [head]
  // Facts arrive ranked (needles first, then newest), so the give-ups come off
  // the TAIL: walk forward, stop at the first item that does not fit. A suffix
  // drop, never a swap.
  for (const f of factItems) {
    if (measured([...items, f]) > BRIEF_TARGET_CHARS) break
    items.push(f)
  }
  if (todos.length) {
    const block = `${TODO_BLOCK_MARK}\n${todos.join("\n")}`
    // The todos ride whole when they fit, else as a count line (still whole).
    if (measured([...items, block]) <= BRIEF_TARGET_CHARS) items.push(block)
    else items.push(`open todos: ${todos.length}`)
  }
  // Backstop: a todo list long enough to blow the cap on its own still yields.
  while (items.length > 1 && measured(items) > BRIEF_HARD_CAP) items.pop()
  return items.join("\n")
}

/** opencode's data DB: env override, else the XDG data dir. Never created. */
function opencodeDbPath(): string {
  const env = String(process.env.OPENCODE_DB ?? "")
  const dataHome = process.env.XDG_DATA_HOME || `${process.env.HOME}/.local/share`
  return env && env !== ":memory:" && (env.includes("/") || env.endsWith(".db"))
    ? env
    : `${dataHome}/opencode/opencode.db`
}

/**
 * The model the live opencode session was last using, as `provider/model`.
 *
 * The config file is not the truth: a user can switch models in the TUI and the
 * session row is the only durable record of that choice. Every agent inherits
 * this one model — there is no per-role routing or variant. Best-effort: no DB
 * / no row is an empty answer, and the CLI falls back to `models.model` or
 * opencode.json.
 */
async function sessionModel(sessionID: string): Promise<string> {
  if (!sessionID) return ""
  try {
    const dbPath = opencodeDbPath()
    if (!(await Bun.file(dbPath).exists())) return ""
    const { Database } = await import("bun:sqlite").catch(() => ({}) as any)
    if (!Database) return ""
    const db = new Database(dbPath, { readonly: true })
    try {
      // `session_v2` is the v2 store; `session` covers an older database.
      for (const table of ["session_v2", "session"]) {
        try {
          const row = db.query(`SELECT model FROM ${table} WHERE id=?`).get(sessionID) as Rec | undefined
          const raw = String((row as Rec | undefined)?.model ?? "")
          if (!raw) continue
          const m = JSON.parse(raw) as Rec
          const provider = String(m?.providerID ?? "").trim()
          const id = String(m?.id ?? m?.modelID ?? "").trim()
          if (!provider || !id) continue
          return `${provider}/${id}`
        } catch {
          /* table missing or a malformed model row: try the next shape */
        }
      }
      return ""
    } finally {
      db.close()
    }
  } catch {
    return ""
  }
}

/** The model the live session runs, so the plan and status agree with a TUI switch. */
async function sessionModelEnv(context?: Rec): Promise<Record<string, string> | undefined> {
  const live = await sessionModel(String(context?.sessionID ?? ""))
  return live ? { HARNESS_SESSION_MODEL: live } : undefined
}

/**
 * The compaction brief in ONE read-only open: newest facts + this session's
 * open todos. The hook used to call facts() then readTodos() — two opens of
 * the same DB per compaction fire for one text. Same queries, same shapes,
 * same text assembly; each half still guarded alone so a drifted table costs
 * only its own section. The brief is assembled by fitBrief (measured budget)
 * out of the same ranking memory_recall uses, so the two agree on which facts
 * matter.
 */
async function compactionBrief(projectDir: string, sessionID: string): Promise<string> {
  const { Database } = await import("bun:sqlite").catch(() => ({}) as any)
  if (!Database) return ""
  try {
    const dbPath = stateDb(projectDir)
    if (!(await Bun.file(dbPath).exists())) return ""
    const db = new Database(dbPath, { readonly: true })
    try {
      const factItems: string[] = []
      try {
        // A wide pool on purpose: fitBrief drops from its tail under budget, so
        // the brief can reach a needle fact older than the newest few.
        const rows = db.query("SELECT text, source FROM facts ORDER BY id DESC LIMIT ?").all(FACT_CANDIDATES) as any[]
        for (const r of rankFacts(rows)) factItems.push(factLine(r))
      } catch {
        /* drifted facts table: todos may still ride */
      }
      const open: Rec[] = []
      try {
        const todos = db.query("SELECT text, status FROM todos WHERE session = ? ORDER BY id").all(sessionID) as Rec[]
        open.push(...todos.filter((t: Rec) => t.status !== "completed" && t.status !== "cancelled"))
      } catch {
        /* no todos table yet */
      }
      if (!factItems.length && !open.length) return ""
      return fitBrief(`${BRIEF_MARK} (durable facts — verify before relying):`, factItems, open.map(todoLine))
    } finally {
      db.close()
    }
  } catch {
    return ""
  }
}

/**
 * Write-through to opencode's OWN todo store: the `todo` table in opencode's
 * data DB (`session_id, content, status, priority, position, time_*`) — the
 * storage opencode's own todo tool wrote before 2.0.14, and what anything
 * reading opencode's database still expects. The harness space stays the
 * source of truth (the sidebar and the Python core read it); this mirror is
 * best-effort on purpose: a busy or missing foreign DB is a log line, never a
 * failed tool call. That is the deep-integration ask — the plan lives in
 * opencode's own store as well as the panel, instead of only a private copy.
 */
async function mirrorOpencodeTodos(sessionID: string, rows: Rec[]): Promise<void> {
  if (!sessionID) return
  try {
    const dbPath = opencodeDbPath()
    const { Database } = await import("bun:sqlite").catch(() => ({}) as any)
    if (!Database) return
    // Never CREATE a foreign app's database: if opencode has never run there
    // is nothing to mirror into, and nothing may be invented on disk.
    if (!(await Bun.file(dbPath).exists())) return
    const db = new Database(dbPath)
    try {
      db.run("PRAGMA busy_timeout=3000")
      // opencode 2.4 no longer ships a `todo` table at all. Writing blind made
      // every todowrite log "no such table: todo" and still claim a mirror; the
      // harness todo space is the source of truth, so skip silently when the
      // host has nowhere to put the copy.
      let hasTodo = false
      try {
        hasTodo = Boolean(db.query(
          "SELECT name FROM sqlite_master WHERE type='table' AND name='todo' LIMIT 1",
        ).get())
      } catch {
        return
      }
      if (!hasTodo) return
      const now = Date.now()
      // One transaction: a crash between the DELETE and the INSERTs must not
      // leave opencode's own table emptier than it was — the mirror either
      // lands whole or rolls back to the previous list.
      db.run("BEGIN IMMEDIATE")
      try {
        db.run("DELETE FROM todo WHERE session_id = ?", sessionID)
        rows.forEach((t: Rec, i: number) =>
          db.run(
            "INSERT INTO todo(session_id, content, status, priority, position, time_created, time_updated) VALUES(?,?,?,?,?,?,?)",
            sessionID,
            t.text,
            t.status,
            t.priority,
            i,
            now,
            now,
          ),
        )
        db.run("COMMIT")
      } catch (e) {
        try {
          db.run("ROLLBACK")
        } catch {
          /* already rolled back */
        }
        throw e
      }
    } finally {
      db.close()
    }
  } catch (e) {
    console.error(`[harness] todo mirror skipped: ${short(e)}`)
  }
}

/** Replace the session's list (the tool's whole contract) and answer with it.
 * Returns null on any DB failure so `todowrite` can report failure instead of
 * a deceptive "0 todos" success; DELETE + INSERTs are one transaction so a
 * failed insert rolls back to the previous list. */
async function writeTodos(projectDir: string, sessionID: string, todos: any): Promise<Rec[] | null> {
  const db = await todoDb(projectDir, true)
  if (!db) return null
  let rows: Rec[] = []
  let committed = false
  try {
    rows = (Array.isArray(todos) ? todos : [])
      .map((t: Rec) => ({
        text: String(t?.content ?? "").replace(/\s+/g, " ").trim().slice(0, 500),
        status: String(t?.status ?? "pending"),
        // opencode-native priority (high/medium/low); only the mirror uses it —
        // the harness space has no priority column and does not need one.
        priority: ["high", "medium", "low"].includes(String(t?.priority ?? ""))
          ? String(t.priority)
          : "medium",
      }))
      .filter((t: Rec) => t.text)
    const now = Date.now()
    db.run("BEGIN IMMEDIATE")
    db.run("DELETE FROM todos WHERE session = ?", sessionID)
    rows.forEach((t: Rec, i: number) =>
      db.run("INSERT INTO todos(session, text, status, ts) VALUES(?,?,?,?)", sessionID, t.text, t.status, now + i),
    )
    db.run("COMMIT")
    committed = true
  } catch (e) {
    if (!committed) {
      try {
        db.run("ROLLBACK")
      } catch {
        /* transaction may not have started or already rolled back */
      }
    }
    console.error(`[harness] todo write failed: ${short(e)}`)
    return null
  } finally {
    try {
      db.close()
    } catch {
      /* already closed */
    }
  }
  // best-effort: local write is the contract; the foreign mirror never fails it
  try {
    await mirrorOpencodeTodos(sessionID, rows)
  } catch {
    /* mirror is best-effort */
  }
  return rows
}

/** Words long enough to be worth matching; falls back to the phrase itself. */
function terms(query: string): string[] {
  const ws = String(query ?? "")
    .split(/\s+/)
    .filter((w) => w.length > 2)
  return [...new Set(ws)].slice(0, 5)
}

/**
 * Per-session recall memory: which questions were already asked and which fact
 * lines were already returned. Re-answering a question whose answer is already
 * in the live context only spends window, so repeats are refused.
 *
 * Module state is the right scope: a new session starts with a fresh context,
 * so its recall state resets with it. Capped so a long-lived process cannot
 * grow it without bound.
 */
interface RecallState {
  queries: string[]
  lines: Set<string>
  ctx: string
  ts: number
  /** Messages already folded into `ctx`, and the hash of the last one: the
   * transcript is append-only between compactions, so the next firing only
   * has to normalize what is new instead of re-walking the whole history. */
  noteCount?: number
  noteHash?: string
}
const RECALL_STATE = new Map<string, RecallState>()
const RECALL_SESSIONS = 200
const RECALL_QUERIES = 50
const RECALL_LINES = 400
/** How much of the session transcript is kept for "already in context" tests. */
const RECALL_CTX_CHARS = 150_000
/** A fact shorter than this is too generic to prove it is already present. */
const RECALL_MIN_PROBE = 24
/** How much of a fact's normalized text must appear in the transcript. */
const RECALL_PROBE_CHARS = 80

export function recallSignature(query: string): string {
  const toks = String(query ?? "").toLowerCase().match(/[a-z0-9]{3,}/g) ?? []
  return [...new Set(toks)].sort().join("|")
}

/**
 * Is this question already answered in this session? A subset counts: after
 * recalling "auth token refresh", asking "auth refresh" asks the same thing.
 */
export function recallAlreadyCovered(query: string, seen: string[]): boolean {
  const sig = recallSignature(query)
  if (!sig) return false
  const want = sig.split("|")
  return seen.some((old) => {
    const have = new Set(String(old).split("|"))
    return want.every((t) => have.has(t))
  })
}

/** Lowercase, punctuation-free text: the shape containment checks compare in. */
export function recallNormalize(text: string): string {
  return String(text ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
}

/**
 * Record the text this session already carries, so recall never hands back a
 * fact the model can already see. The "context" hook fires before each
 * generation with the full message history, which is exactly the window.
 */
export function recallNoteContext(sessionID: string, messages: any): void {
  const state = recallState(sessionID)
  if (!state || !Array.isArray(messages) || !messages.length) return
  // Append-only fast path: when the message the last call ended on is still
  // the same row, only the new tail is normalized. A compaction rewrites the
  // array, the hash check fails, and the next branch rebuilds from scratch.
  const seenCount = Number(state.noteCount ?? 0)
  let from = 0
  if (seenCount > 0 && seenCount <= messages.length) {
    const prev = messages[seenCount - 1]
    if (prev && histHash(memMessageText(prev)) === String(state.noteHash ?? "")) {
      from = seenCount
    }
  }
  const parts: string[] = []
  for (let i = from; i < messages.length; i++) {
    const t = memMessageText(messages[i])
    if (t) parts.push(t)
  }
  // Slice before normalizing so a long session is not re-walked every turn;
  // punctuation removal only shrinks text, so 4x the kept size is a safe tail.
  const raw = parts.join("\n")
  const tail = raw.length > RECALL_CTX_CHARS * 4 ? raw.slice(-RECALL_CTX_CHARS * 4) : raw
  const blob = recallNormalize(tail)
  if (blob) {
    // The kept window is the tail of the whole transcript, so appending this
    // call's blob (or replacing it after a rebuild) is the same answer for a
    // fraction of the work.
    const merged = from > 0 && state.ctx ? `${state.ctx} ${blob}` : blob
    state.ctx = merged.length > RECALL_CTX_CHARS ? merged.slice(-RECALL_CTX_CHARS) : merged
  } else if (from === 0) {
    state.ctx = ""
  }
  state.noteCount = messages.length
  state.noteHash = histHash(memMessageText(messages[messages.length - 1] as Rec))
}

/**
 * Is this fact line already in the session transcript? Compares the fact TEXT
 * (source tag stripped) against the normalized transcript, using an 80-char
 * prefix so a truncated fact line still matches the full sentence it came
 * from. Short facts never match: a 20-char fragment appears in prose by luck.
 */
export function recallInSession(line: string, blob: string): boolean {
  if (!blob) return false
  const body = String(line ?? "").replace(/^-\s*\[[^\]]*\]\s*/, "")
  const core = recallNormalize(body)
  if (core.length < RECALL_MIN_PROBE) return false
  return blob.includes(core.slice(0, RECALL_PROBE_CHARS))
}

function recallState(sessionID: string): RecallState | undefined {
  if (!sessionID) return undefined
  let state = RECALL_STATE.get(sessionID)
  if (!state) {
    if (RECALL_STATE.size >= RECALL_SESSIONS) {
      const oldest = RECALL_STATE.keys().next().value
      if (oldest !== undefined) RECALL_STATE.delete(oldest)
    }
    state = { queries: [], lines: new Set(), ctx: "", ts: Date.now() }
    RECALL_STATE.set(sessionID, state)
  }
  state.ts = Date.now()
  return state
}

/**
 * Curated lessons (MEMORY.md) matching the query, newest last.
 *
 * MEMORY.md is the evidence-gated layer above raw facts; recall used to read
 * only the facts table, so a project whose lessons file held the answer still
 * answered "nothing recalled" (observed live).
 */
async function lessonFacts(projectDir: string, ws: string[], limit = 5): Promise<string[]> {
  try {
    const fs = await import("node:fs/promises")
    let text = ""
    try {
      text = await fs.readFile(`${projectDir}/.opencode/harness/MEMORY.md`, "utf8")
    } catch {
      return []
    }
    const entries = text.split("\n")
      .filter((line) => line.startsWith("- "))
      .map((line) => line.slice(2).trim())
      .filter(Boolean)
    if (!entries.length) return []
    const q = ws.map((w) => w.toLowerCase()).filter(Boolean)
    const hits = q.length ? entries.filter((line) => q.some((w) => line.toLowerCase().includes(w))) : []
    // A non-empty query that matched nothing must answer nothing — falling
    // back to the newest entries would present unrelated lessons as recall.
    return (q.length ? hits : entries).slice(-limit).map((line) => `lesson: ${line}`)
  } catch {
    return []
  }
}

/** Keyword recall for the memory_recall tool. "" means nothing relevant. */
async function recallFacts(query: string, projectDir: string,
                           sessionID = ""): Promise<string> {
  const state = recallState(sessionID)
  if (state && recallAlreadyCovered(query, state.queries)) {
    return "(already recalled in this session — use the earlier result; nothing repeated)"
  }
  const ws = terms(query)
  let lines: string[]
  if (ws.length) lines = await facts(projectDir, ws)
  else {
    const whole = String(query ?? "").trim()
    lines = whole.length > 2 ? await facts(projectDir, [whole]) : []
  }
  // A query with no searchable term must not return the newest lessons as if
  // they answered it (the same rule the facts path follows).
  const lessons = (ws.length || /[A-Za-z0-9]{3}/.test(String(query ?? "")))
    ? await lessonFacts(projectDir, ws)
    : []
  if (lessons.length) {
    const seen = new Set(lines.map((line) => line.toLowerCase()))
    for (const line of lessons) if (!seen.has(line.toLowerCase())) lines.push(line)
  }
  if (state) {
    const sig = recallSignature(query)
    if (sig) state.queries = [...state.queries, sig].slice(-RECALL_QUERIES)
    // Two filters: facts the transcript already shows (this turn's context),
    // then facts an earlier recall in this session already returned.
    const visible = state.ctx ? lines.filter((l) => !recallInSession(l, state.ctx)) : lines
    const fresh = visible.filter((l) => !state.lines.has(l))
    for (const line of lines) state.lines.add(line)
    if (state.lines.size > RECALL_LINES) {
      state.lines = new Set([...state.lines].slice(-RECALL_LINES))
    }
    if (!fresh.length) {
      if (visible.length) {
        return "(no new facts — everything for this query was already recalled in this session)"
      }
      return lines.length
        ? "(no new facts — this query's facts are already in this session's context)"
        : ""
    }
    return fresh.join("\n")
  }
  return lines.join("\n")
}

// ---------------------------------------------------------------------------
// 6. Auto-memory: live turns persist durable facts with zero model effort.
//
// The Python loop path (run_turn -> capture_turn in harness/memory.py) is
// healthy, but live opencode sessions never run through it — the plugin only
// ever READ facts (memory_recall, compaction brief), so nothing was stored
// and recall + the Memory panel sat on stale mock junk.
//
// There is NO post-turn hook in opencode 2.x to hang this on. Evidence: the
// server binary's hook-name literals are compaction|context|generate|title|
// model.request|http.request|http.response|execute.before|after|sdk|language
// (+ experimental.ws.handshake) — none fires after a turn carrying its text.
// v2.6.7's EventContext (ctx.event.subscribe) is an async event stream used
// below for experimental.job.updated background status, not a per-session turn
// hook carrying the assistant message text this needs. The session "context"
// hook is the closest automatic point: it
// fires before each generation with the full message history ({sessionID,
// agent, messages} — the same payload the plan-mode plugin splices reminders
// into), so the previous assistant message is always visible. Two honest
// costs of that placement: the turn's FINAL message is captured on the NEXT
// context build (next turn, or compaction), and progress granularity is
// per-assistant-message deduped by text, not per-turn. The Python loop still
// owns exact per-turn done/blocked marking — that needs a verified signal
// (a test run that actually came back clean) this hook cannot see, so notes
// written here are always `progress`, never `done`.
//
// Row parity with harness/memory.py (same facts(text,source,ts-seconds)
// shape the TUI humanizer and recall already parse — no new schema):
// durable lines go in with source "turn" (what remember() writes), progress
// notes as `progress [ses]: headline` with source "progress" (what
// progress() writes), with _is_junk_turn parity (empty, or a mock echo next
// to real facts, gets no note), secret refusal, dupe check and the
// writer-side fact cap ("cap by the writer, retention by prune()").
// Opt-out: memory.enabled=false in <project>/.opencode/harness.jsonc or the
// user harness.jsonc (fail-open; no parent-dir walk-up — one line below says
// so). The title/compaction plumbing agents generate no user-visible turns
// and are skipped. Never throws into generation; a host without session
// hooks just loses auto-memory, same degrade rule as the other hooks.
// ---------------------------------------------------------------------------

const MEM_MAX_FACT_LEN = 1000
const MEM_HEADLINE_LIMIT = 160
const MEM_LINES_PER_MSG = 3
const MEM_SEEN_PER_SESSION = 200
const MEM_DEFAULT_MAX_FACTS = 2000
const MEM_DEFAULT_CAP_LINES = 200
/** Default when budgets.worker_timeout_s is absent (parity with rlm.worker_timeout). */
const WORKER_TIMEOUT_DEFAULT_S = 600
const MEM_MIN_EVIDENCE = 2
const MEM_MAX_EVIDENCE_LEN = 8000
const MEM_MAX_GIST_LEN = 200
/** Rows the never-promoted staging queue may hold before the oldest are dropped. */
const MEM_PENDING_CAP = 500
/** History truncation parity with add_message() in harness/store.py. */
const HIST_MAX_CONTENT = 20000
const HIST_MAX_FTS = 8000
const MEM_HEADER = "# MEMORY.md — durable facts (cap {cap} lines, evidence-backed lessons only)"

/** Same durable-line vocabulary as IMPORTANT_MARKERS in harness/memory.py. */
const MEM_MARKERS = [
  "decision:", "decided", "root cause", "fixed:", "fix:", "fixed ", "added:",
  "verified:", "verified ", "lesson:", "migration", "breaking", "blocked",
  "blocker:", "next step", "todo:", "note:", "important:", "gotcha",
  "remember:", "constraint:", "requirement:", "must ", "never ", "always ",
]
const MEM_OUTCOME =
  /\b(passed|failing|failed|regression|tests? (pass|fail)|reproduced|timeout|permission denied|not found|traceback|done|fixed|verified|success)\b/i
/** Narration, not knowledge (parity with NARRATION_RE in harness/memory.py):
 * "I'll check the log…" is where the work was, not a durable fact. */
const MEM_NARRATION =
  /^(i\b|i['’]|we\b|we['’]|my\b|me\b|let me\b|let['’]s\b|now\b|next\b|first\b|second\b|then\b|okay\b|ok\b|hmm\b|wait\b|so\b|also\b|but\b|actually\b|here['’]s\b|looking\b|checking\b|reading\b|running\b)/i
/** A line cut off by the writer is a fragment, not a statement. */
const MEM_FRAGMENT_TAIL = ["…", "..."]
/** Buckets that stage for manual `memory approve` but NEVER auto-promote:
 * status-report verbs that appear in ordinary progress chatter (a release note
 * saying "fixed …" or "verified …" is not a lesson). Anything shorter than 4
 * chars (e.g. the "fix" bucket) is generic too — see memPromotable. */
const MEM_GENERIC_LESSONS = ["outcome", "lesson", "note", "todo", "fixed", "verified", "added"]
/** Same credential shapes as SECRET_RES in harness/memory.py. The generic
 * `name = value` rule is separate so it can skip placeholder RHS values. */
const MEM_SECRETS = [
  /\b(sk|xoxb|ghp|gho|aiza|AKIA)[-_A-Za-z0-9]{12,}/,
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/,
  /\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}/,
]
const MEM_GENERIC_SECRET = /\b(api[_-]?key|password|passwd|secret|token)\b\s*[:=]\s*(\S{8,})/gi
/** A RHS that READS a credential is not itself a credential. Mirrors
 * `_PLACEHOLDER_VALUE` in harness/memory.py (A11). */
const MEM_PLACEHOLDER_VALUE = /^(?:process\.env|os\.(?:environ|getenv)|env(?:iron)?\[|\$\{?[A-Za-z_]|<[^<>]{1,}>|your[_-]|xxx+|\*{3,}|\.{3,}|redacted|changeme|placeholder|example|\[\[hb:[a-f0-9]{8}-\d+\]\])/i

/** message→text parse cache: one context fire walks the same history objects
 * twice (assistant texts, then the history tail) — parse each object once.
 * WeakMap, so entries die with the message objects; no growth concern. */
const memTextCache = new WeakMap<object, string>()

/** per-text parse cache: one fire derives lines+headline for facts and again
 * for lessons over the same fresh texts — parse once. Bounded (oldest first);
 * keys are exact (limit + full text), so hits are never approximate. */
const memParseCache = new Map<string, any>()
function memCachePut(k: string, v: any): void {
  memParseCache.set(k, v)
  if (memParseCache.size > 200) {
    const oldest = memParseCache.keys().next().value
    if (oldest !== undefined) memParseCache.delete(oldest)
  }
}
function memNormalize(text: unknown): string {
  const t = String(text ?? "").replace(/\s+/g, " ").trim()
  return t.replace(/^(?:[-*•]\s+|\d+[.)]\s+)/, "")
}

function memSecret(text: string): boolean {
  const t = String(text ?? "")
  if (MEM_SECRETS.some((r) => r.test(t))) return true
  const re = new RegExp(MEM_GENERIC_SECRET.source, MEM_GENERIC_SECRET.flags)
  let m: RegExpExecArray | null
  while ((m = re.exec(t)) !== null) {
    const value = String(m[2] ?? "")
    if (!MEM_PLACEHOLDER_VALUE.test(value)) return true
  }
  return false
}

/** The durable lines of one assistant message (mirrors important_lines()). */
function memImportantLines(text: string, limit = MEM_LINES_PER_MSG): string[] {
  const ck = `lines:${limit}:${text}`
  const hit = memParseCache.get(ck)
  if (Array.isArray(hit)) return hit
  const out: string[] = []
  let fenced = false
  for (const raw of String(text ?? "").split("\n")) {
    const stripped = raw.trim()
    if (stripped.startsWith("```") || stripped.startsWith("~~~")) {
      fenced = !fenced
      continue
    }
    if (fenced) continue
    const line = memNormalize(raw)
    if (line.length < 20 || line.length > 400) continue
    if (/^[|+>$/#!]/.test(line) || line.startsWith("/")) continue
    if (/^(\.\.\.|\d+\s*[|:])/.test(line)) continue
    const low = line.toLowerCase()
    if (!(MEM_MARKERS.some((m) => low.startsWith(m) || low.includes(` ${m}`)) || MEM_OUTCOME.test(line))) continue
    // Narration and truncation are turn chatter, never durable lines.
    if (MEM_NARRATION.test(line) || MEM_FRAGMENT_TAIL.some((t) => line.endsWith(t))) continue
    if (!out.includes(line)) out.push(line)
  }
  const res = out.slice(0, limit)
  memCachePut(ck, res)
  return res
}

/** One-line summary of a message, for the progress note (mirrors headline()).
 * The first line is usually the model announcing its next move; skip those and
 * truncated fragments, keep the first line that says something, and fall back
 * to the first line when there is nothing else (never lose the note). */
function memHeadline(text: string, limit = MEM_HEADLINE_LIMIT): string {
  const ck = `head:${limit}:${text}`
  const hit = memParseCache.get(ck)
  if (typeof hit === "string") return hit
  let first = ""
  let res = ""
  for (const raw of String(text ?? "").split("\n")) {
    const line = memNormalize(raw)
    if (line.length < 8) continue
    if (/^(```|~~~|#|\||\+|>)/.test(line)) continue
    if (!first) first = line
    if (MEM_NARRATION.test(line) || MEM_FRAGMENT_TAIL.some((t) => line.endsWith(t))) continue
    res = line.slice(0, limit)
    break
  }
  memCachePut(ck, res || first.slice(0, limit))
  return res || first.slice(0, limit)
}

/** True when a message deserves no progress note (mirrors _is_junk_turn()). */
function memIsJunk(headlineText: string, hasFacts = false): boolean {
  const h = memNormalize(headlineText)
  return !h || (h.startsWith("[mock:") && hasFacts)
}

/** Assistant text out of a session message, tolerating both known shapes
 * ({role, content} and {info, parts}; content/parts as text parts, strings,
 * or one string). Unknown shapes yield "" rather than a throw. */
function memMessageText(m: Rec): string {
  try {
    if (m && typeof m === "object") {
      const hit = memTextCache.get(m)
      if (hit !== undefined) return hit
    }
    let out = ""
    const parts = Array.isArray(m?.content) ? m.content : Array.isArray(m?.parts) ? m.parts : null
    if (parts) {
      out = parts
        .map((p: any) => (typeof p === "string" ? p : p?.type === "text" && typeof p?.text === "string" ? p.text : ""))
        .join("\n")
    } else if (typeof m?.content === "string") out = m.content
    else if (typeof m?.text === "string") out = m.text
    if (m && typeof m === "object") memTextCache.set(m, out)
    return out
  } catch {
    /* malformed message */
    return ""
  }
}

/**
 * The memory block of the config layer, read cheaply: project
 * <root>/.opencode/harness.jsonc (project_config_file in harness/paths.py)
 * walking up to $HOME with nearest winning — the same chain load_config() in
 * harness/config.py merges, so a nested-dir project agrees with the CLI —
 * then the user file ($HARNESS_HOME, else ~/.harness) as the base layer.
 * Comment lines are stripped with the same (^\s)// rule the Python loader
 * uses; only enabled/max_facts are picked out, so a half-written file cannot
 * break anything. Fail-open: unreadable means enabled with defaults.
 */
interface MemorySettings {
  enabled: boolean
  maxFacts: number
  capLines: number
  workerTimeoutS: number
  skillNudge: boolean
}

/** Config changes are rare; the context hook fires before every generation and
 * asked this twice each time (nudge + capture), re-reading the user file and
 * every ancestor project file. A short TTL keeps an edit visible within two
 * seconds without paying file I/O on the hottest hook in the plugin. */
const MEMORY_CFG_TTL_MS = 2000
const MEMORY_CFG_CACHE = new Map<string, { at: number; value: MemorySettings }>()

async function memoryConfig(projectDir: string): Promise<MemorySettings> {
  const hit = MEMORY_CFG_CACHE.get(projectDir)
  if (hit && Date.now() - hit.at < MEMORY_CFG_TTL_MS) return hit.value
  const value = await readMemoryConfig(projectDir)
  if (MEMORY_CFG_CACHE.size >= 50) {
    const oldest = MEMORY_CFG_CACHE.keys().next().value
    if (oldest !== undefined) MEMORY_CFG_CACHE.delete(oldest)
  }
  MEMORY_CFG_CACHE.set(projectDir, { at: Date.now(), value })
  return value
}

/**
 * Every config file the Python loader reads, base layer first: the user file
 * then each ancestor's project file, farthest first, so the nearest wins.
 * Shared by the memory settings and the plugin's project opt-in.
 */
async function configCandidates(projectDir: string): Promise<string[]> {
  const projectFiles: string[] = []
  try {
    const { resolve, dirname } = await import("node:path")
    const home = String(process.env.HOME ?? "")
    let cur = resolve(projectDir)
    for (;;) {
      projectFiles.push(`${cur}/.opencode/harness.jsonc`)
      const parent = dirname(cur)
      if ((home && cur === home) || parent === cur || cur === "/") break
      cur = parent
    }
  } catch {
    projectFiles.push(`${projectDir}/.opencode/harness.jsonc`)
  }
  return [
    `${process.env.HARNESS_HOME || `${process.env.HOME}/.harness`}/harness.jsonc`,
    ...projectFiles.reverse(),
  ]
}

/**
 * The plugin is inert in a project nobody opted into: replacing the default
 * agent and registering extra tools in an unrelated opencode session is not a
 * default. `project` means "only where `.opencode/harness.jsonc` or the
 * `.opencode/harness/` state dir exists", `global` means everywhere, `off`
 * means nowhere. Pure: tested under node.
 */
export function pluginActive(scope: unknown, hasProjectState: boolean): boolean {
  const s = String(scope ?? "project").trim().toLowerCase()
  if (s === "off") return false
  if (s === "global") return true
  return hasProjectState
}

/** Resolve `plugin.scope` for this project and whether it opted in. */
async function pluginGate(directory: string): Promise<{ active: boolean; why: string }> {
  const { existsSync } = await import("node:fs")
  let scope = "project"
  let optedIn = existsSync(`${directory}/.opencode/harness`)
  for (const file of await configCandidates(directory)) {
    let code = ""
    try {
      if (!(await Bun.file(file).exists())) continue
      code = stripJsonc(await Bun.file(file).text())
    } catch {
      continue
    }
    if (file.includes("/.opencode/harness.jsonc")) optedIn = true
    const blk = code.match(/"plugin"\s*:\s*\{([^}]*)\}/)?.[1] ?? ""
    const found = blk.match(/"scope"\s*:\s*"(project|global|off)"/i)?.[1]
    if (found) scope = found.toLowerCase()
  }
  const active = pluginActive(scope, optedIn)
  return { active, why: `plugin.scope=${scope}, ${optedIn ? "project opted in" : "no project opt-in"}` }
}

async function readMemoryConfig(projectDir: string): Promise<MemorySettings> {
  let enabled = true
  let maxFacts = MEM_DEFAULT_MAX_FACTS
  let capLines = MEM_DEFAULT_CAP_LINES
  let workerTimeoutS = WORKER_TIMEOUT_DEFAULT_S
  // Skill routing hint follows the same chain (nearest wins, fail-open).
  let skillNudge = true
  // Candidates, farthest-first so the nearest wins — user file first as the
  // base, mirroring load_config's defaults < user < ancestor… < nearest.
  for (const file of await configCandidates(projectDir)) {
    let raw = ""
    try {
      if (!(await Bun.file(file).exists())) continue
      raw = await Bun.file(file).text()
    } catch {
      continue
    }
    const code = stripJsonc(raw)
    const mem = code.match(/"memory"\s*:\s*\{([^}]*)\}/)?.[1] ?? ""
    // Nearest file wins (later candidates override), mirroring _deep_merge.
    if (/"enabled"\s*:\s*false/.test(mem)) enabled = false
    else if (/"enabled"\s*:\s*true/.test(mem)) enabled = true
    const cap = mem.match(/"max_facts"\s*:\s*(-?\d+)/)?.[1]
    if (cap !== undefined) {
      const n = parseInt(cap, 10)
      if (Number.isFinite(n)) maxFacts = n
    }
    // Same chain as max_facts above; clamped at write time like _write_entries.
    const lines = mem.match(/"cap_lines"\s*:\s*(-?\d+)/)?.[1]
    if (lines !== undefined) {
      const n = parseInt(lines, 10)
      if (Number.isFinite(n)) capLines = n
    }
    // Worker liveness shares this chain (nearest wins): the workers-table
    // sweep retires queued/running rows older than budgets.worker_timeout_s,
    // mirroring rlm.worker_timeout in harness/rlm.py.
    const budgets = code.match(/"budgets"\s*:\s*\{([^}]*)\}/)?.[1] ?? ""
    const timeout = budgets.match(/"worker_timeout_s"\s*:\s*(-?\d+)/)?.[1]
    if (timeout !== undefined) {
      const n = parseInt(timeout, 10)
      // A non-positive timeout would retire even a just-inserted row.
      if (Number.isFinite(n) && n > 0) workerTimeoutS = n
    }
    // "skills": { "nudge": false } — off by default means nothing; true/absent
    // keeps the per-turn skill hint (see nudgeSkills).
    const skillsBlk = code.match(/"skills"\s*:\s*\{([^}]*)\}/)?.[1] ?? ""
    if (/"nudge"\s*:\s*false/.test(skillsBlk)) skillNudge = false
    else if (/"nudge"\s*:\s*true/.test(skillsBlk)) skillNudge = true
  }
  return { enabled, maxFacts, capLines, workerTimeoutS, skillNudge }
}

/** Read-write open of the project state DB, creating the live tables in the
 * store.py shape when this project has never run the harness CLI (the same
 * create-on-write precedent as the todos table). Null when unusable. */
const MEM_MIGRATED = new Set<string>()

async function memDb(projectDir: string): Promise<any> {
  try {
    const { Database } = await import("bun:sqlite").catch(() => ({}) as any)
    if (!Database) return null
    const { mkdirSync, chmodSync, openSync, closeSync } = await import("node:fs")
    const dir = `${projectDir}/.opencode/harness`
    mkdirSync(dir, { recursive: true, mode: 0o700 })
    try { chmodSync(dir, 0o700) } catch { /* best-effort on an existing dir */ }
    const dbPath = stateDb(projectDir)
    // Pre-create 0600 before SQLite opens it, so a fresh DB is never
    // group/world-readable even briefly (same rule as store.py).
    try {
      const fd = openSync(dbPath, "a", 0o600)
      closeSync(fd)
    } catch { /* new Database will report an unusable path */ }
    const secureDbFiles = () => {
      for (const file of [dbPath, `${dbPath}-wal`, `${dbPath}-shm`]) {
        try { chmodSync(file, 0o600) } catch { /* file not created yet */ }
      }
    }
    secureDbFiles()
    const db = new Database(dbPath)
    db.run("PRAGMA busy_timeout=3000")
    try { db.run("PRAGMA journal_mode=WAL") } catch { /* keep the existing mode */ }
    try { db.run("PRAGMA synchronous=NORMAL") } catch { /* connection-local hint */ }
    if (MEM_MIGRATED.has(dbPath)) {
      secureDbFiles()
      return db
    }
    db.run("CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, source TEXT, ts INTEGER)")
    // Same live FTS contract as store.py: triggers keep facts_fts in step with
    // every insert/delete so recall's FTS queries see plugin-written facts.
    try {
      db.run("CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, tokenize='porter')")
      db.run("CREATE TRIGGER IF NOT EXISTS facts_fts_ai AFTER INSERT ON facts BEGIN INSERT INTO facts_fts(rowid, text) VALUES (new.id, new.text); END")
      db.run("CREATE TRIGGER IF NOT EXISTS facts_fts_ad AFTER DELETE ON facts BEGIN DELETE FROM facts_fts WHERE rowid = old.id; END")
    } catch {
      /* fts5 unavailable: facts table still works, recall degrades to LIKE */
    }
    // Normalized-unique facts (same migration as store._migrate): clear any
    // pre-index duplicates keeping the oldest row, then enforce uniqueness so
    // concurrent plugin/Python writers cannot both insert the same fact.
    try {
      db.run("DELETE FROM facts WHERE id NOT IN (SELECT MIN(id) FROM facts GROUP BY lower(text))")
    } catch {
      /* facts table drift */
    }
    try {
      db.run("DELETE FROM facts_fts WHERE rowid NOT IN (SELECT id FROM facts)")
    } catch {
      /* facts_fts absent or empty */
    }
    try {
      db.run("CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_norm ON facts(lower(text))")
    } catch {
      /* pre-existing duplicates on a locked DB: retry next open */
    }
    try {
      const ftsN = Number((db.query("SELECT COUNT(*) AS n FROM facts_fts").get() as any)?.n ?? 0)
      const factsN = Number((db.query("SELECT COUNT(*) AS n FROM facts").get() as any)?.n ?? 0)
      if (ftsN < factsN) {
        db.run("INSERT INTO facts_fts(rowid, text) SELECT id, text FROM facts f WHERE NOT EXISTS (SELECT 1 FROM facts_fts WHERE rowid = f.id)")
      }
    } catch {
      /* backfill best-effort */
    }
    db.run(
      "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, role TEXT, content TEXT, ts INTEGER)",
    )
    db.run("CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(content, session UNINDEXED, tokenize='porter')")
    db.run("CREATE TABLE IF NOT EXISTS context_mark(session TEXT PRIMARY KEY, seen INTEGER)")
// Additive migration for pre-epoch marks: a no-op
// once the column exists (fresh DBs get it below), never a failure on old DBs.
// captureHistory reads it in its own try and falls back to the count-only key.
try {
  db.run("ALTER TABLE context_mark ADD COLUMN last_hash TEXT")
} catch {
  /* column already exists */
}
    db.run("CREATE TABLE IF NOT EXISTS pending(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, name TEXT, diff TEXT, gist TEXT, ts INTEGER)")
    db.run(
      "CREATE TABLE IF NOT EXISTS workers(id TEXT PRIMARY KEY, session TEXT, name TEXT, category TEXT, model TEXT, status TEXT, cost REAL, updated INTEGER)",
    )
    // Additive migration: opencode 2.3 runs subagents in the background, so the
    // tool call's row must remember WHICH child session to watch. A no-op once
    // the column exists, never a failure on an old DB.
    try {
      db.run("ALTER TABLE workers ADD COLUMN child TEXT")
    } catch {
      /* column already exists */
    }
    // Which skills this session actually loaded. One row per skill per session
    // (a repeat load refreshes `ts`), so the panel can show usage instead of
    // dumping the whole installed catalogue.
    db.run(
      "CREATE TABLE IF NOT EXISTS skill_uses(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, name TEXT, ts INTEGER)",
    )
    MEM_MIGRATED.add(dbPath)
    secureDbFiles()
    return db
  } catch {
    return null
  }
}

/** Store one durable fact (mirrors save_fact(): length floor, secret
 * refusal on both forms, case-insensitive dupe check, writer-side cap). */
function memSaveFact(db: any, text: string, source: string, maxFacts: number): number {
  try {
    const norm = memNormalize(text).slice(0, MEM_MAX_FACT_LEN)
    if (norm.length < 8 || memSecret(norm) || memSecret(String(text ?? ""))) return 0
    const dupe = db.query("SELECT 1 FROM facts WHERE lower(text)=lower(?) LIMIT 1").get(norm) as any
    if (dupe) return 0
    // Conflict-safe insert: idx_facts_norm (store._migrate + memDb) is the
    // real dedupe guard; OR IGNORE + changes() keep a lost race truthful (0).
    const info = db.run(
      "INSERT OR IGNORE INTO facts(text,source,ts) VALUES(?,?,?)",
      norm,
      source,
      Math.floor(Date.now() / 1000),
    )
    const changes = Number(
      info?.changes ?? (db.query("SELECT changes() AS n").get() as any)?.n ?? 0,
    )
    if (!changes) return 0
    const id = Number(
      info?.lastInsertRowid ?? (db.query("SELECT last_insert_rowid() AS id").get() as any)?.id ?? 0,
    )
    if (maxFacts > 0) {
      const n = Number((db.query("SELECT COUNT(*) AS n FROM facts").get() as any)?.n ?? 0)
      if (n > maxFacts) {
        db.run("DELETE FROM facts WHERE id NOT IN (SELECT id FROM facts ORDER BY id DESC LIMIT ?)", maxFacts)
      }
    }
    return id || 0
  } catch {
    return 0
  }
}

/** Per-session in-process dedupe + append cursor (the context hook fires once
 * per generation, often with the same history twice). `count` + `lastHash`
 * mirror captureHistory's epoch mark so only the unseen assistant tail is
 * normalized; the LRU cap bounds session entries in a long-lived process.
 * Survives nothing by design — the DB dupe check is the cross-restart backstop. */
interface MemSeenState {
  seen: Set<string>
  count: number
  lastHash: string
}
const memSeen = new Map<string, MemSeenState>()
const MEM_SEEN_SESSIONS = 100
function memSeenFor(sessionID: string): MemSeenState {
  const existing = memSeen.get(sessionID)
  if (existing) {
    memSeen.delete(sessionID)
    memSeen.set(sessionID, existing)
    return existing
  }
  if (memSeen.size >= MEM_SEEN_SESSIONS) {
    const oldest = memSeen.keys().next().value
    if (oldest !== undefined) memSeen.delete(oldest)
  }
  const created: MemSeenState = { seen: new Set<string>(), count: 0, lastHash: "" }
  memSeen.set(sessionID, created)
  return created
}

// ---------------------------------------------------------------------------
// History feed: the retired headless writer (add_message in store.py) stored
// every turn's user/assistant text into messages/messages_fts with 20k/8k
// truncation, and recall()'s snippet half reads that FTS index. Live sessions
// never run through it, so the index sat empty. The context hook already sees
// the full {sessionID, messages} history, so it appends only the unseen tail:
// a persistent per-session high-water-mark (context_mark, survives restarts —
// the in-memory cursor alone would re-append everything after a restart). The
// mark also stores a hash of the last captured message: a count says how far
// we got, not whether the row under that count is still the same row, so an
// edited tail is re-captured instead of being skipped forever.
// Cost is bounded by the same 20k/8k truncation parity.
// ---------------------------------------------------------------------------

function histRole(m: Rec): string {
  return String(m?.role ?? m?.info?.role ?? "unknown").slice(0, 32)
}

/**
 * Short stable hash of one message's text — the EPOCH half of the dedupe key.
 * An in-memory Set of captured ids cannot survive a restart, so the key that
 * decides "have I seen this?" has to live in the DB, and it has to carry the
 * epoch: the count alone says how far we got, not WHETHER the row under that
 * count is still the same row. FNV-1a/32 — collision-safe enough to answer
 * "was this message edited?", and it is a dedupe hint, never a store key.
 */
function histHash(text: unknown): string {
  const s = String(text ?? "")
  let h = 0x811c9dc5
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return h.toString(16)
}

async function captureHistory(db: any, sessionID: string, messages: any): Promise<void> {
  if (!sessionID || !Array.isArray(messages) || !messages.length) return
  try {
    let start = 0
    try {
      const row = db.query("SELECT seen FROM context_mark WHERE session = ?").get(sessionID) as any
      start = Number(row?.seen ?? 0) || 0
    } catch {
      start = 0
    }
    // A rewritten history (e.g. a compaction summary replacing the transcript)
    // sits below the old mark: re-baseline from zero so the summary is captured.
    if (start > messages.length) start = 0
    // Epoch check on the last message the mark already covers. The count says
    // how far we got, not WHETHER the row under that count is still the same
    // row: when the host rewrites the tail in place, an edited message would
    // otherwise be skipped forever (the early return below is hit long before
    // the tail grows again). A hash mismatch re-captures from the prior mark;
    // a match leaves the unseen tail alone, so nothing is written twice.
    if (start > 0) {
      try {
        const mark = db.query("SELECT last_hash FROM context_mark WHERE session = ?").get(sessionID) as any
        const last = histHash(memMessageText(messages[start - 1] as Rec))
        if (mark && String(mark.last_hash ?? "") !== last) start = Math.max(0, start - 1)
      } catch {
        /* no last_hash column (pre-migration DB): the count-only key still works */
      }
    }
    if (start >= messages.length) return
    const now = Math.floor(Date.now() / 1000)
    // A compaction rewrites the transcript and resets `start` to 0, but the
    // surviving tail is already stored: without this set every compaction
    // re-appended those rows (and their FTS copies), so recall's snippet half
    // returned duplicates. Only a rebuild needs the guard; an append cannot
    // repeat a row the mark already covers.
    const known = new Set<string>()
    if (start === 0) {
      try {
        const rows = db.query(
          "SELECT content FROM messages WHERE session=? ORDER BY id DESC LIMIT 1000",
        ).all(sessionID) as Rec[]
        for (const r of rows) known.add(String(r?.content ?? ""))
      } catch {
        /* no messages table yet: nothing to dedupe against */
      }
    }
    for (let i = start; i < messages.length; i++) {
      const raw = memMessageText(messages[i] as Rec)
      if (!memNormalize(raw)) continue
      // B7: never persist raw transcript text with secrets to sessions.db.
      // Redact to session placeholders first; if anything credential-shaped
      // still survives (redactor disabled or a shape it missed), suppress it.
      let safe = redactTextSafe(raw, sessionID)
      if (memSecret(safe) || detectSecretSpans(safe).length > 0) safe = "[redacted]"
      const clipped = safe.slice(0, HIST_MAX_CONTENT)
      if (known.has(clipped)) continue
      known.add(clipped)
      try {
        db.run(
          "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
          sessionID,
          histRole(messages[i] as Rec),
          clipped,
          now,
        )
        try {
          db.run("INSERT INTO messages_fts(content,session) VALUES(?,?)", safe.slice(0, HIST_MAX_FTS), sessionID)
        } catch {
          /* fts is best-effort; the row above is the record */
        }
      } catch {
        /* one bad row never blocks the rest */
      }
    }
    try {
      db.run("INSERT OR REPLACE INTO context_mark(session,seen) VALUES(?,?)", sessionID, messages.length)
    } catch {
      /* high-water-mark best-effort; the next firing retries the tail */
    }
    try {
      db.run(
        "UPDATE context_mark SET last_hash = ? WHERE session = ?",
        histHash(memMessageText(messages[messages.length - 1] as Rec)),
        sessionID,
      )
    } catch {
      /* pre-migration DB without the column: the count-only key still works */
    }
  } catch {
    /* never break generation */
  }
}

// ---------------------------------------------------------------------------
// Lesson loop: ports stage_lesson/auto_refine from harness/memory.py. Each
// durable assistant line (the same memImportantLines vocabulary that feeds the
// facts) stages one evidence excerpt into `pending`; when >=2 DISTINCT
// excerpts share a lesson name the lesson auto-writes to the project's
// MEMORY.md (cap-enforced, secret-refused, dupe-checked — same guarantees as
// add_lesson) and the staged rows are consumed. Junk parity with
// _is_junk_turn plus the secret rules: mock/empty/secret excerpts never stage.
// Trigger is assistant text only — tool output is never staged.
// ---------------------------------------------------------------------------

/** Lesson bucket for one durable line: its leading marker, else "outcome". */
function memLessonName(line: string): string {
  const low = memNormalize(line).toLowerCase()
  for (const m of MEM_MARKERS) {
    if (low.startsWith(m) || low.includes(` ${m}`)) return m.replace(/[:\s]+$/, "").slice(0, 80) || "lesson"
  }
  return "outcome"
}

/**
 * True when a bucket may auto-promote at >=2 distinct excerpts. Generic
 * buckets (the MEM_GENERIC_LESSONS stoplist, or anything shorter than 4
 * chars) still stage — the manual `memory approve` path reads them — but
 * status chatter must never become a "lesson" on its own.
 */
function memPromotable(name: string): boolean {
  const n = String(name ?? "").trim().toLowerCase()
  return n.length >= 4 && !MEM_GENERIC_LESSONS.includes(n)
}

/** Stage one evidence excerpt (mirrors stage_lesson(): no dedupe here —
// distinctness is the promotion gate, computed in memEvidence). */
function memStageLesson(db: any, name: string, excerpt: string, gist: string): number {
  try {
    db.run("INSERT INTO pending(kind,name,diff,gist,ts) VALUES(?,?,?,?,?)",
      "lesson",
      String(name ?? "lesson").slice(0, 80),
      String(excerpt ?? "").slice(0, MEM_MAX_EVIDENCE_LEN),
      String(gist ?? "").slice(0, MEM_MAX_GIST_LEN),
      Math.floor(Date.now() / 1000),
    )
    // Bounded growth: rows that never reach a promotable bucket are never
    // consumed, so the table used to grow forever (731 rows in this project).
    try {
      // Same scope as prune_pending() in memory.py: lessons are the unbounded
      // bucket; a staged skill draft waits for a human and is never trimmed.
      db.run("DELETE FROM pending WHERE kind='lesson' AND id NOT IN "
        + "(SELECT id FROM pending WHERE kind='lesson' ORDER BY id DESC LIMIT ?)",
        MEM_PENDING_CAP)
    } catch {
      /* cap is best-effort; the excerpt itself is already staged */
    }
    return Number(db.query("SELECT last_insert_rowid() AS id").get()?.id ?? 0) || 0
  } catch {
    return 0
  }
}

/** The distinct excerpts staged for a lesson (mirrors evidence()). */
function memEvidence(db: any, name: string): string[] {
  try {
    const rows = db.query("SELECT diff FROM pending WHERE kind='lesson' AND name=? ORDER BY id").all(name) as any[]
    const seen = new Set<string>()
    const out: string[] = []
    for (const r of rows) {
      const n = memNormalize(r?.diff).slice(0, 600)
      if (n && !seen.has(n)) {
        seen.add(n)
        out.push(n)
      }
    }
    return out
  } catch {
    return []
  }
}

/** Append one lesson entry to the project MEMORY.md (mirrors add_lesson():
 * secret refusal, dupe check, line cap). Entries are `- [name] body` lines. */
async function memAddLesson(memoryPath: string, name: string, text: string, capLines: number): Promise<boolean> {
  const body = memNormalize(text)
  if (!body || memSecret(body)) return false
  const entry = `- [${String(name ?? "lesson").slice(0, 60)}] ${body.slice(0, 500)}`
  try {
    let header = ""
    const entries: string[] = []
    if (await Bun.file(memoryPath).exists()) {
      let pastHeader = false
      for (const ln of (await Bun.file(memoryPath).text()).split("\n")) {
        if (ln.startsWith("- ")) pastHeader = true
        if (ln.startsWith("- ")) entries.push(ln)
        else if (!pastHeader) header = header ? `${header}\n${ln}` : ln
      }
      header = header.trim()
    }
    if (entries.includes(entry)) return false
    entries.push(entry)
    const cap = Math.max(1, Math.floor(Number(capLines) || MEM_DEFAULT_CAP_LINES))
    const kept = entries.length > cap ? entries.slice(-cap) : entries
    const head = header || MEM_HEADER.replace("{cap}", String(cap))
    await Bun.write(memoryPath, `${head}\n${kept.length ? `${kept.join("\n")}\n` : ""}`)
    return true
  } catch {
    return false
  }
}

/** Promote lessons with >=2 distinct excerpts (mirrors auto_refine()). */
async function memAutoRefine(db: any, memoryPath: string, capLines: number, minEvidence = MEM_MIN_EVIDENCE): Promise<string[]> {
  const promoted: string[] = []
  let rows: any[] = []
  try {
    rows = db.query(
      "SELECT name, COUNT(DISTINCT diff), COUNT(*) FROM pending WHERE kind='lesson' GROUP BY name",
    ).all() as any[]
  } catch {
    return []
  }
  for (const r of rows) {
    const vals = (Array.isArray(r) ? r : Object.values(r ?? {})) as any[]
    const name = String(vals[0] ?? "")
    if (!name) continue
    // Generic buckets stage for manual `memory approve` but never auto-promote:
    // their rows stay pending (not consumed) so a human can still review them.
    if (!memPromotable(name)) continue
    const ev = memEvidence(db, name)
    if (ev.length < Math.max(2, minEvidence)) continue
    let gist = name
    try {
      const g = db.query("SELECT gist FROM pending WHERE kind='lesson' AND name=? ORDER BY id DESC LIMIT 1").get(name) as any
      if (String(g?.gist ?? "").trim()) gist = String(g.gist).trim()
    } catch {
      /* keep the name */
    }
    // The durable line is the lesson, not the log: the gist alone, cut on a
    // word boundary (parity with headline(..., limit=200) in memory.py). An
    // earlier version pasted two excerpts after a separator and cut them
    // mid-word; the excerpts stay in the DB as evidence.
    const head = memHeadline(gist, 200)
    const sp = head.lastIndexOf(" ")
    const text = (sp > 100 ? head.slice(0, sp) : head).trimEnd() || gist
    if (await memAddLesson(memoryPath, name, text, capLines)) promoted.push(name)
    try {
      db.run("DELETE FROM pending WHERE kind='lesson' AND name=?", name)
    } catch {
      /* consume best-effort */
    }
  }
  return promoted
}

async function captureLessons(db: any, projectDir: string, fresh: string[], capLines: number): Promise<string[]> {
  try {
    for (const t of fresh) {
      // Mock-model echoes are the harness talking to itself, never evidence.
      if (memNormalize(memHeadline(t)).startsWith("[mock:")) continue
      for (const line of memImportantLines(t)) {
        // Normalization must never hide a credential: check the staged form.
        if (memSecret(line)) continue
        memStageLesson(db, memLessonName(line), line, line.slice(0, 120))
      }
    }
    // The same file the Python writer owns (memory_file() -> paths.state_file()
    // in harness/memory.py), so both sides append to one set of lessons. The
    // state dir is no longer the project root, so a project that never ran
    // harness may not have it yet: mkdir first (idempotent — memDb made it).
    const dir = stateDir(projectDir)
    const { mkdirSync } = await import("node:fs")
    mkdirSync(dir, { recursive: true })
    return await memAutoRefine(db, `${dir}/MEMORY.md`, capLines)
  } catch {
    return []
  }
}

/**
 * Capture one context-hook firing into the state DB: durable lines of each
 * new assistant message (source "turn") plus one progress note from the
 * newest message's headline. Best-effort and silent: never throws.
 */
async function captureMemory(projectDir: string, sessionID: string, agent: unknown, messages: any): Promise<void> {
  if (!sessionID || !Array.isArray(messages) || !messages.length) return
  if (/^(title|compaction)$/i.test(String(agent ?? ""))) return
  const cfg = await memoryConfig(projectDir)
  if (!cfg.enabled) return
  // Cursor/hash parity with captureHistory: append-only histories only
  // normalize the unseen tail; a rewritten transcript rebuilds from zero.
  const state = memSeenFor(sessionID)
  let start = 0
  if (state.count > 0 && state.count <= messages.length) {
    const prev = messages[state.count - 1] as Rec
    if (histHash(memMessageText(prev)) === state.lastHash) start = state.count
  }
  const fresh: string[] = []
  const admitted: string[] = []
  for (let i = start; i < messages.length; i++) {
    const m = messages[i] as Rec
    const role = String(m?.role ?? m?.info?.role ?? "")
    if (role !== "assistant") continue
    const t = memMessageText(m)
    if (!t) continue
    const n = memNormalize(t)
    if (!n) continue
    const h = histHash(n)
    if (state.seen.has(h) || admitted.includes(h)) continue
    admitted.push(h)
    fresh.push(t)
  }
  const db = await memDb(projectDir)
  if (!db) return
  try {
    // The history tail advances on every role (a user-only turn still grows
    // the transcript), so it runs before the fresh-assistant gate below.
    await captureHistory(db, sessionID, messages)
    if (fresh.length) {
      let hasFacts = false
      for (const t of fresh) {
        for (const line of memImportantLines(t)) {
          if (memSaveFact(db, line, "turn", cfg.maxFacts)) hasFacts = true
        }
      }
      const head = memHeadline(fresh[fresh.length - 1])
      if (!memIsJunk(head, hasFacts)) {
        memSaveFact(db, `progress [${sessionID.slice(0, 24)}]: ${head}`.slice(0, MEM_MAX_FACT_LEN), "progress", cfg.maxFacts)
      }
      // Same firing, same guards: one staged lesson excerpt per durable line
      // (auto-promoted at 2 distinct excerpts).
      await captureLessons(db, projectDir, fresh, cfg.capLines)
    }
    // Advance only after the DB work completed: a missing/failed DB retries
    // the same tail next firing instead of losing it.
    for (const h of admitted) {
      state.seen.add(h)
      while (state.seen.size > MEM_SEEN_PER_SESSION) {
        const oldest = state.seen.values().next().value
        if (oldest === undefined) break
        state.seen.delete(oldest)
      }
    }
    state.count = messages.length
    state.lastHash = histHash(memMessageText(messages[messages.length - 1] as Rec))
  } finally {
    try {
      db.close()
    } catch {
      /* already closed */
    }
  }
}

/** Per-file unified-diff summary: one line per changed file, no line bodies. */
function diffSummary(text: string): string {
  const files: Array<{ name: string; add: number; del: number; hunks: number }> = []
  for (const line of text.split("\n")) {
    const head = /^diff --git a\/(.+?) b\/(.+)$/.exec(line)
    if (head) {
      files.push({ name: head[2], add: 0, del: 0, hunks: 0 })
      continue
    }
    const cur = files[files.length - 1]
    if (!cur) continue
    if (line.startsWith("@@")) cur.hunks++
    else if (line.startsWith("+") && !line.startsWith("+++")) cur.add++
    else if (line.startsWith("-") && !line.startsWith("---")) cur.del++
  }
  if (!files.length) return ""
  const add = files.reduce((n, f) => n + f.add, 0)
  const del = files.reduce((n, f) => n + f.del, 0)
  const shown = files.slice(0, 40).map((f) => `  ${f.name} +${f.add} -${f.del} (${f.hunks} hunk${f.hunks === 1 ? "" : "s"})`)
  if (files.length > shown.length) shown.push(`  ... ${files.length - shown.length} more files`)
  return `${files.length} file${files.length === 1 ? "" : "s"} changed, +${add} -${del}:\n${shown.join("\n")}`
}

/** Per-key JSON shape summary: types, sizes and array counts, not values. */
function jsonSummary(text: string): string {
  let root: unknown
  try {
    root = JSON.parse(text)
  } catch {
    return ""
  }
  const MAX_LINES = 40
  const MAX_KEYS = 12
  const describe = (v: any): string => {
    if (Array.isArray(v)) return `${v.length} item${v.length === 1 ? "" : "s"}`
    if (v && typeof v === "object") return `${Object.keys(v).length} keys`
    if (typeof v === "string") return `string(${v.length})`
    if (v === null) return "null"
    return `${typeof v} ${String(v).slice(0, 40)}`
  }
  const lines: string[] = []
  const walk = (v: any, prefix: string, depth: number): void => {
    if (lines.length >= MAX_LINES) return
    if (Array.isArray(v)) {
      lines.push(`${prefix || "root"}[] ${describe(v)}`)
      if (v.length && depth < 2) walk(v[0], `${prefix}[0].`, depth + 1)
      return
    }
    if (v && typeof v === "object") {
      if (!prefix) lines.push(`object: ${describe(v)}`)
      const keys = Object.keys(v)
      for (const k of keys.slice(0, MAX_KEYS)) {
        if (lines.length >= MAX_LINES) break
        const child = v[k]
        if (child && typeof child === "object") walk(child, `${prefix}${k}.`, depth + 1)
        else lines.push(`${prefix}${k}: ${describe(child)}`)
      }
      if (keys.length > MAX_KEYS) lines.push(`${prefix}... ${keys.length - MAX_KEYS} more keys`)
      return
    }
    lines.push(`${prefix || "root"}: ${describe(v)}`)
  }
  walk(root, "", 0)
  return lines.join("\n")
}

/** Structured replacement for head/tail when the body is JSON or a diff. */
function structuredSummary(raw: string): string {
  const t = raw.trim()
  if (t.startsWith("{") || t.startsWith("[")) {
    const body = jsonSummary(t)
    return body
      ? `${body}\n  [harness: json summary of ${t.length} chars — filter with jq (keys/values) for the full body.]`
      : ""
  }
  if (/^diff --git /m.test(t)) {
    const body = diffSummary(t)
    return body
      ? `${body}\n  [harness: diff summary of ${t.length} chars — re-run git diff -- <path> for the body.]`
      : ""
  }
  return ""
}

function condenseText(raw: string, command = ""): string {
  // Never cut a body that already reports its own truncation: the host's read
  // tool already says "continue with offset", and a second cut destroys the
  // anchor the agent needs to continue.
  if (CONDENSE_ALREADY.test(raw)) return raw
  const cmd = String(command ?? "").trim().toLowerCase()
  const lines = raw.replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, "").split("\n")
  const kept: string[] = []
  let run: string[] = []
  const flush = () => {
    if (run.length >= 3) kept.push(run[0], `... [${run.length - 1} repeated lines] ...`)
    else kept.push(...run)
    run = []
  }
  for (const ln of lines) {
    if (run.length && ln === run[0]) run.push(ln)
    else {
      flush()
      run = [ln]
    }
  }
  flush()
  // caveman_lite port (harness/compress.py): filler-strip with code/URL/JSON/
  // path protection, then blank-run collapse and adjacent-dupe drop. Leading
  // indentation is kept (tool output, not prose — caveman stripped it).
  let out = stripFillers(kept.join("\n")).split("\n")
  // Per-command head/tail budgets (the FILTERS head/tail column); the default
  // window is the old 24/48/20 shape. Elision keeps the head and tail and
  // hoists mid-window ERROR_LINEs — errors are sacred even inside the cut.
  const budget = condenseBudget(command)
  // Evidence output (matches, diffs, file bodies) is not prose: keep every line
  // under the hard cap. Above it, fall back to the budget so one giant dump
  // cannot flood the context.
  const evidence = CONDENSE_EVIDENCE.test(cmd) && out.join("\n").length <= CONDENSE_EVIDENCE_CAP
  if (!evidence && raw.length > CONDENSE_OVER) {
    const structured = structuredSummary(raw)
    if (structured && raw.length - structured.length >= CONDENSE_MIN_SAVED) return structured
  }
  if (!evidence && out.length > budget.max) {
    const head = out.slice(0, budget.head)
    const tail = budget.tail > 0 ? out.slice(-budget.tail) : []
    const mid = out.slice(budget.head, out.length - tail.length)
    const sacred = mid.filter((ln) => ERROR_LINE.test(ln))
    out = [...head, `... [${mid.length - sacred.length} lines elided] ...`, ...sacred, ...tail]
  }
  const text = out.join("\n")
  const saved = raw.length - text.length
  const pct = Math.round(100 * saved / Math.max(1, raw.length))
  // Pay for the marker: a 5-char trim and a "0%" notice are pure noise, and
  // the notice made the result longer than the raw body.
  if (saved < CONDENSE_MIN_SAVED || pct < CONDENSE_MIN_PCT) return raw
  return `${text}\n  [harness: condensed ${pct}% (${raw.length} → ${text.length} chars). Head and tail kept; re-run a narrower command for the middle.]`
}

/** Filler words the prose condenser strips (port of FILLER_RE). */
const CONDENSE_FILLER = /\b(very|really|quite|rather|basically|essentially|actually|just|simply|in order to|due to the fact that|it is important to note that|as a matter of fact|for all intents and purposes)\b/gi
const CONDENSE_CODE = /```[\s\S]*?```|`[^`\n]+`/g
const CONDENSE_URL = /https?:\/\/\S+/g
const CONDENSE_JSON = /\{[^{}]{20,}\}|\[[^\[\]]{20,}\]/g
const CONDENSE_PATH = /(?:~?\/[A-Za-z0-9_.\-]+)+\/?/g

/** Per-command head/tail budgets (port of the FILTERS head/tail column). */
const CONDENSE_BUDGETS: Array<{ cmds: string[]; head: number; tail: number; max: number }> = [
  { cmds: ["ls", "find", "grep", "rg", "cat", "lsblk", "df", "ps"], head: 30, tail: 20, max: 60 },
  { cmds: ["pytest", "python", "python3", "uv"], head: 8, tail: 10, max: 40 },
  { cmds: ["npm", "npx", "node", "bun", "tsc", "eslint"], head: 6, tail: 8, max: 40 },
  { cmds: ["git"], head: 10, tail: 10, max: 60 },
  { cmds: ["pip", "poetry"], head: 4, tail: 6, max: 25 },
]
const CONDENSE_DEFAULT = { head: 24, tail: 20, max: 48 }

function condenseBudget(command: string): { head: number; tail: number; max: number } {
  const cmd = String(command ?? "").trim().split(/\s+/)[0]?.toLowerCase() ?? ""
  for (const b of CONDENSE_BUDGETS) if (cmd && b.cmds.includes(cmd)) return b
  return CONDENSE_DEFAULT
}

/** Best-effort command name out of an execute.after event (shape differs by host version). */
function condenseCommand(event: Rec): string {
  const cands = [event?.command, event?.tool, event?.toolName, event?.name, event?.input?.command, event?.args?.command]
  for (const c of cands) if (typeof c === "string" && c.trim()) return c
  return ""
}

/** Filler-strip with placeholder protection (port of caveman_lite's vault). */
function stripFillers(text: string): string {
  const vault: string[] = []
  const stash = (m: string): string => {
    vault.push(m)
    return `\x00V${vault.length - 1}\x00`
  }
  let tmp = text
    .replace(CONDENSE_CODE, stash)
    .replace(CONDENSE_URL, stash)
    .replace(CONDENSE_JSON, stash)
    .replace(CONDENSE_PATH, stash)
  tmp = tmp.replace(CONDENSE_FILLER, "")
  tmp = tmp.replace(/[ \t]+/g, " ").replace(/\n{3,}/g, "\n\n")
  const lines: string[] = []
  let prev: string | null = null
  for (const ln of tmp.split("\n")) {
    const line = ln.trimEnd()
    if (line === prev && line.trim()) continue
    prev = line
    lines.push(line)
  }
  return lines
    .join("\n")
    .replace(/\x00V(\d+)\x00/g, (_m, i) => vault[Number(i)] ?? _m)
}

/** Shrink oversized tool output in place; errors pass through untouched. */
function condenseToolResult(event: Rec): void {
  if (!event || event.status === "error") return
  const result = event.result
  if (!result || typeof result !== "object") return
  const content = result.content
  if (!Array.isArray(content)) return
  const tool = String(event.tool ?? "")
  for (const part of content) {
    if (!part || part.type !== "text" || typeof part.text !== "string") continue
    // The read tool truncates with an exact "continue at offset", and a skill
    // body is a procedure: condensing either destroys the anchor.
    if (tool === "read" || tool === "read_files" || tool === "skill_view" || tool === "skill") continue
    if (part.text.length <= CONDENSE_OVER) continue
    if (ERROR_LINE.test(part.text)) continue
    part.text = condenseText(part.text, condenseCommand(event))
  }
}

// ---------------------------------------------------------------------------
// 7. Worker rows: the subagent tool is registered through the standard
//    tool.transform/add path (opencode.tool.subagent, codemode:false) and every
//    model tool call runs through the one Tool.execute dispatch, which triggers
//    execute.before ({tool, sessionID, id, input}) before the call and
//    execute.after ({tool, id, status, ...}) on completion — verified against
//    the opencode v2.0.18 server bundle (see the item-4 probe notes). So
//    execute.before on a subagent call INSERTs a queued row into the existing
//    `workers` table and execute.after marks it done/error. Both names are
//    matched: `subagent` (live) and `task` (legacy alias). An aborted call
//    never fires execute.after, so every touch of the table also retires
//    queued/running rows older than budgets.worker_timeout_s to `timeout`
//    (sweepStaleWorkers) — the terminal state the old pool wrote. Stale stays
//    computed, never written — the TUI already does that — and only
//    queued/running rows ever transition, so a terminal row is never clobbered.
// ---------------------------------------------------------------------------

/** Tool names that spawn a subagent session (live name + legacy alias). */
const WORKER_TOOLS = new Set(["subagent", "task"])

/**
 * Record one skill load for this session. The panel reads this table to show
 * "used in this session" instead of the installed catalogue; a repeat load
 * moves the row to the top rather than adding a duplicate. Both the harness
 * `skill_view` tool and opencode's native `skill` tool route through here
 * (see the tool handler and the execute.before hook), and the harness prefix is
 * stripped so the name matches what the panel lists.
 */
async function recordSkillUse(projectDir: string, sessionID: string, name: unknown): Promise<void> {
  const id = String(name ?? "").trim().replace(/^harness-/, "").slice(0, 120)
  if (!id || !sessionID) return
  const db = await memDb(projectDir)
  if (!db) return
  try {
    db.run("DELETE FROM skill_uses WHERE session = ? AND name = ?", sessionID, id)
    db.run("INSERT INTO skill_uses(session, name, ts) VALUES(?,?,?)", sessionID, id, Math.floor(Date.now() / 1000))
  } catch {
    /* table missing or busy: skill loading must never fail over bookkeeping */
  } finally {
    try {
      db.close()
    } catch {
      /* already closed */
    }
  }
}

// ---------------------------------------------------------------------------
// 7b. Native background job observation (opencode v2.6.7+):
//     ctx.event.subscribe({types:["experimental.job.updated"], signal}) yields
//     Job.Info updates. A subagent job carries childSessionID, the same id the
//     workers table stores in `child`, so terminal updates finish the row
//     directly and workerFinished no longer needs the detached ctx.session.wait
//     race. Older hosts (no ctx.event) keep that fallback unchanged.
// ---------------------------------------------------------------------------
let NATIVE_JOBS_ACTIVE = false
const PENDING_JOBS_MAX = 500
const pendingJobs = new Map<string, string>()

/** Map a native Job.Status to a workers-row status ("" = ignore). */
export function jobWorkerStatus(status: string): string {
  switch (String(status ?? "")) {
    case "completed":
      return "done"
    case "error":
    case "cancelled":
      return "error"
    case "running":
      return "running"
    default:
      return ""
  }
}

function rememberPendingJob(child: string, status: string): void {
  if (!child || (status !== "done" && status !== "error")) return
  pendingJobs.set(child, status)
  while (pendingJobs.size > PENDING_JOBS_MAX) {
    const oldest = pendingJobs.keys().next().value
    if (oldest === undefined) break
    pendingJobs.delete(oldest)
  }
}

function jobInfoFromEvent(event: Rec): Rec | null {
  if (!event || typeof event !== "object") return null
  if (event.type && event.type !== "experimental.job.updated" && !event.kind) return null
  const info = event?.data?.info ?? event?.payload?.info ?? event?.info ?? (event?.kind ? event : event?.data)
  if (!info || typeof info !== "object") return null
  if (info.kind !== undefined && info.kind !== "subagent") return null
  return info
}

async function applyJobUpdate(directory: string, event: Rec): Promise<void> {
  try {
    const info = jobInfoFromEvent(event)
    if (!info) return
    const child = String(info?.childSessionID ?? info?.child ?? "").trim()
    if (!child) return
    const status = jobWorkerStatus(String(info?.status ?? ""))
    if (!status) return
    const db = await memDb(directory)
    if (!db) return
    try {
      let changes: number | undefined
      try {
        const res = db.run(
          "UPDATE workers SET status=?, updated=? WHERE child=? AND status IN ('queued','running')",
          status,
          Math.floor(Date.now() / 1000),
          child,
        )
        if (typeof res?.changes === "number") changes = res.changes
      } catch {
        /* table missing or busy */
      }
      if (status === "running") return
      if (changes !== undefined && changes > 0) return
      let hasRow = false
      try {
        hasRow = Boolean((db.query("SELECT 1 AS n FROM workers WHERE child=? LIMIT 1").get(child) as any)?.n)
      } catch {
        /* table missing */
      }
      // Event-before-execute ordering: no row carries this child yet, so keep
      // the terminal result for workerFinished to apply when it records it.
      if (!hasRow) rememberPendingJob(child, status)
    } finally {
      try {
        db.close()
      } catch {
        /* already closed */
      }
    }
  } catch {
    /* one job event never breaks the listener */
  }
}

function subscribeNativeJobs(ctx: Rec, directory: string, log: (m: string) => void): boolean {
  try {
    if (typeof ctx?.event?.subscribe !== "function") return false
    const controller = new AbortController()
    const stream = ctx.event.subscribe({
      types: ["experimental.job.updated"],
      signal: controller.signal,
    })
    const consume = async (iterable: any): Promise<void> => {
      if (!iterable) return
      const resolved = typeof iterable.then === "function" ? await iterable : iterable
      if (!resolved) return
      if (
        typeof resolved[Symbol.asyncIterator] !== "function" &&
        typeof resolved[Symbol.iterator] !== "function"
      ) return
      for await (const event of resolved) {
        try {
          await applyJobUpdate(directory, event)
        } catch {
          /* one bad event never kills the stream */
        }
      }
    }
    void consume(stream).catch((e: unknown) => {
      log(`native job subscription ended: ${short(e)}`)
    })
    return true
  } catch (e) {
    log(`native job subscription failed: ${short(e)}`)
    return false
  }
}

/**
 * Retire worker rows an aborted call left behind. execute.after (which flips
 * queued→done/error) never fires on abort/server-restart, so without this a
 * `queued` row — and the TUI's `N active` count over it — lingers forever.
 * Rows still queued/running past the worker timeout flip to `timeout`, the
 * terminal state the old pool already wrote (TERMINAL in harness/rlm.py); the
 * `stale` verdict string is never written — that stays `harness doctor`'s
 * computed rule (`budgets.worker_timeout_s` × 2). `updated` is kept so the
 * row keeps its stuck age for the panel; only queued/running rows ever match,
 * so a terminal row is never clobbered. A row tracking a background child
 * gets twice the timeout before the restart-safe sweep retires it: the live
 * detached wait owns the normal terminal transition, but a lost/hung child
 * must not leave `running` forever. Best-effort like the memory tables: a
 * missing or busy table costs nothing and never breaks tool execution.
 */
function sweepStaleWorkers(db: any, timeoutS: number): void {
  try {
    const gap = Math.floor(Number(timeoutS) || WORKER_TIMEOUT_DEFAULT_S)
    if (gap <= 0) return
    const now = Math.floor(Date.now() / 1000)
    db.run(
      "UPDATE workers SET status='timeout' WHERE status IN ('queued','running') AND ((child IS NULL OR child='') AND updated < ? OR (child IS NOT NULL AND child <> '' AND updated < ?))",
      now - gap,
      now - gap * 2,
    )
  } catch {
    /* table missing or busy */
  }
}

// ---------------------------------------------------------------------------
// 7c. Shell execution monitor (opencode v2.6.7+):
//     Foreground model `shell` calls are wrapped so the first streamed output
//     returns a running result early while the original command keeps running;
//     its exit later arrives as one session.synthetic notice. Background shells
//     get a one-time first-output synthetic (the host still sends its own exit
//     completion). Every foreground wait uses the host's -1 sentinel so there
//     is no fixed execution-time guess; timeout:0 would still fall back to the
//     host's 120s default. Automation and Code Mode shells are left untouched.
//     Child (subagent) sessions are never monitored: a synthetic notice sent
//     after the subagent finishes would wake it again, so their shells run
//     directly and send no notices.
//     Feature-detected by setup: absent ctx.event/session.synthetic/tool.transform
//     leaves older hosts byte-for-byte on their previous paths.
// ---------------------------------------------------------------------------

const SHELL_EXCERPT_MAX = 4000
const SHELL_OUTPUT_GRACE_MS = 50 // fast-command coalescing only, never an execution-time guess
const SHELL_OUTPUT_POLL_MS = 250 // output-file observation tick only, never a command timeout
const SHELL_ENTRIES_MAX = 500
const SHELL_PENDING_MAX = 500
const SHELL_NOTICE_DESC = "harness shell monitor"

/** Only a clean exited status with code 0 is success. */
function shellExitIsError(exit: unknown, status: unknown): boolean {
  return !(status === "exited" && exit === 0)
}

/** Which notice a shell state calls for ("" = wait for output/exit). */
function shellTriggerKind(state: { status?: unknown; exit?: unknown; hasOutput?: unknown }): "output" | "error" | "done" | "" {
  const status = state?.status
  if (status === "exited" || status === "timeout" || status === "killed") {
    return shellExitIsError(state?.exit, status) ? "error" : "done"
  }
  return state?.hasOutput === true ? "output" : ""
}

/**
 * Patch the host shell timeout and report how the wrapper should monitor.
 * Host compute: `we = "timeout" in input ? input.timeout : undefined` then
 * `Ie = ... Math.min(we || 120000, 600000)`; `we || 120000` makes timeout:0
 * still wait 120s, while a negative timeout (-1) is truthy and the foreground
 * wait path only backgrounds when waitTimeout > 0. So -1 waits until settle
 * with no execution-time timeout guess. Automation and Code Mode shells are
 * skipped untouched; background shells keep their own host timeout.
 */
function shellTimeoutPatch(input: Rec, context: Rec | undefined): { input: Rec; monitor: "foreground" | "background" | "skip" } {
  if (context?.automation !== undefined || context?.codemode === true) {
    return { input, monitor: "skip" }
  }
  if (input?.background === true) {
    return { input, monitor: "background" }
  }
  return { input: { ...(input ?? {}), timeout: -1 }, monitor: "foreground" }
}

function shellBoundExcerpt(excerpt: unknown): string {
  const s = String(excerpt ?? "")
  return s.length > SHELL_EXCERPT_MAX ? `${s.slice(0, SHELL_EXCERPT_MAX - 1)}…` : s
}

/** Concise, deterministic synthetic-notice text for one shell monitor event. */
function shellNoticeText(info: Rec, kind: "output" | "error" | "done", excerpt: string): string {
  const id = String(info?.id ?? "shell")
  const command = String(info?.command ?? "")
  const file = String(info?.file ?? "")
  const status = String(info?.status ?? "")
  const exit = info?.exit
  const body = shellBoundExcerpt(excerpt)
  if (kind === "output") {
    const lines = [
      `Shell ${id} is still running: ${command}`,
      `First output:\n${body || "(no output yet)"}`,
      file ? `Output file: ${file}` : "",
      "The shell keeps running; you will be notified when it exits.",
    ]
    return lines.filter((line) => line !== "").join("\n")
  }
  if (kind === "error") {
    let reason: string
    if (status === "exited" && typeof exit === "number") reason = `exited with code ${exit}`
    else if (typeof exit === "number") reason = `status ${status || "error"}, exit code ${exit}`
    else reason = `status ${status || "error"}`
    const lines = [
      `Shell ${id} failed (${reason}): ${command}`,
      body ? `Output:\n${body}` : "",
    ]
    return lines.filter((line) => line !== "").join("\n")
  }
  const exitCode = typeof exit === "number" ? exit : 0
  const lines = [
    `Shell ${id} finished with exit code ${exitCode}: ${command}`,
    body ? `Output:\n${body}` : "",
  ]
  return lines.filter((line) => line !== "").join("\n")
}

/** Build a host-compatible shell tool result from observed shell state. */
function shellResultWithOutput(info: Rec, kind: "output" | "error" | "done", excerpt: string): Rec {
  const id = info?.id
  const file = info?.file
  const started = Number(info?.time?.started)
  const completedRaw = info?.time?.completed
  const completed = typeof completedRaw === "number" && Number.isFinite(completedRaw) ? completedRaw : Date.now()
  let wallTimeSeconds = 0
  if (Number.isFinite(started) && started > 0 && Number.isFinite(completed)) {
    const wall = (completed - started) / 1000
    if (Number.isFinite(wall) && wall > 0) wallTimeSeconds = Math.round(wall * 1000) / 1000
  }
  const output: Rec = {
    output: shellBoundExcerpt(excerpt),
    exitCode: kind === "output" ? null : (typeof info?.exit === "number" ? info.exit : null),
    truncated: false,
    wallTimeSeconds,
  }
  if (file) output.fullOutputPath = file
  if (info?.pid !== undefined && info?.pid !== null) output.pid = info.pid
  if (kind === "output") {
    output.shellID = id
  } else {
    if (info?.signal !== undefined) output.signal = info.signal
    if (info?.killed !== undefined) output.killed = info.killed
  }
  let metadata: Rec
  if (kind === "output") {
    metadata = { status: info?.status || "running", shellID: id }
  } else {
    metadata = { status: info?.status || (kind === "done" ? "exited" : "error") }
    if (typeof info?.exit === "number") metadata.exitCode = info.exit
  }
  return {
    output,
    content: [{ type: "text", text: shellNoticeText(info, kind, excerpt) }],
    metadata,
  }
}

interface ShellOutputHit {
  entry: ShellEntry
  info: Rec
  excerpt: string
}

interface ShellPending {
  sessionID: string
  callID: string
  contextCallID: string
  command: string
  mode: "foreground" | "background"
  correlated: boolean
  removed: boolean
  resolveOutput?: (hit: ShellOutputHit) => void
  entry?: ShellEntry
  createdAt: number
}

interface ShellEntry {
  id: string
  info: Rec
  file: string
  sessionID: string
  callID: string
  command: string
  mode: "foreground" | "background"
  foreground: boolean
  notified: boolean
  outputTriggered: boolean
  earlyReturned: boolean
  terminal: boolean
  terminalNoticeSent: boolean
  lastExcerpt: string
  outputResolve?: (hit: ShellOutputHit) => void
  watcher?: any
  pollTimer?: any
}

const shellEntries = new Map<string, ShellEntry>()
const shellPendingByCall = new Map<string, ShellPending>()
const shellPendingBySession = new Map<string, ShellPending[]>()
const shellPendingOrder: ShellPending[] = []

function unregisterShellPending(pending: ShellPending | undefined | null): void {
  if (!pending) return
  pending.removed = true
  if (pending.callID && shellPendingByCall.get(pending.callID) === pending) shellPendingByCall.delete(pending.callID)
  const list = shellPendingBySession.get(pending.sessionID)
  if (list) {
    const idx = list.indexOf(pending)
    if (idx >= 0) list.splice(idx, 1)
    if (!list.length) shellPendingBySession.delete(pending.sessionID)
  }
  const orderIdx = shellPendingOrder.indexOf(pending)
  if (orderIdx >= 0) shellPendingOrder.splice(orderIdx, 1)
}

function registerShellPending(pending: ShellPending): void {
  if (pending.callID && !shellPendingByCall.has(pending.callID)) shellPendingByCall.set(pending.callID, pending)
  let list = shellPendingBySession.get(pending.sessionID)
  if (!list) {
    list = []
    shellPendingBySession.set(pending.sessionID, list)
  }
  list.push(pending)
  shellPendingOrder.push(pending)
  while (shellPendingOrder.length > SHELL_PENDING_MAX) {
    const oldest = shellPendingOrder[0]
    if (!oldest) break
    unregisterShellPending(oldest)
  }
}

function matchShellPending(sessionID: string, callID: string, command: string): ShellPending | null {
  if (!sessionID) return null
  if (callID) {
    const direct = shellPendingByCall.get(callID)
    if (
      direct &&
      !direct.removed &&
      direct.sessionID === sessionID &&
      (direct.callID === callID || direct.contextCallID === callID)
    ) return direct
  }
  const list = shellPendingBySession.get(sessionID) ?? []
  if (callID) {
    const byCall = list.find((p) => !p.removed && (p.callID === callID || p.contextCallID === callID))
    if (byCall) return byCall
  }
  return list.find((p) => !p.removed && p.command === command) ?? null
}

function stopShellObservation(entry: ShellEntry): void {
  if (entry.watcher) {
    try { entry.watcher.close?.() } catch { /* watcher already closed */ }
    entry.watcher = undefined
  }
  if (entry.pollTimer) {
    try { clearInterval(entry.pollTimer) } catch { /* timer already cleared */ }
    entry.pollTimer = undefined
  }
}

function dropShellEntry(entry: ShellEntry | undefined | null): void {
  if (!entry) return
  stopShellObservation(entry)
  entry.outputResolve = undefined
  if (shellEntries.get(entry.id) === entry) shellEntries.delete(entry.id)
}

function addShellEntry(entry: ShellEntry): void {
  shellEntries.set(entry.id, entry)
  while (shellEntries.size > SHELL_ENTRIES_MAX) {
    let victim: ShellEntry | undefined
    for (const candidate of shellEntries.values()) {
      if (candidate === entry) continue
      // Never evict an entry with a live foreground output waiter; oldest
      // terminal/notified entries are the only reclaimable ones.
      if (!candidate.outputResolve && (candidate.terminal || candidate.notified)) {
        victim = candidate
        break
      }
    }
    if (!victim) break
    dropShellEntry(victim)
  }
}

async function readShellExcerpt(file: string): Promise<string> {
  if (!file) return ""
  try {
    const fsp: any = await import("node:fs/promises")
    const fh = await fsp.open(file, "r")
    try {
      const buf = new Uint8Array(SHELL_EXCERPT_MAX)
      const res = await fh.read(buf, 0, SHELL_EXCERPT_MAX, 0)
      const n = Math.max(0, Math.min(Number(res?.bytesRead ?? 0) || 0, SHELL_EXCERPT_MAX))
      return new TextDecoder().decode(buf.subarray(0, n))
    } finally {
      try { await fh.close() } catch { /* already closed */ }
    }
  } catch {
    return ""
  }
}

async function sendShellSynthetic(ctx: Rec, log: (m: string) => void, payload: Rec): Promise<void> {
  try {
    if (typeof ctx?.session?.synthetic !== "function") return
    await ctx.session.synthetic(payload)
  } catch (e) {
    log(`shell monitor synthetic failed: ${short(e)}`)
  }
}

/**
 * True when the shell's session is a child (subagent) session. Hosts without
 * ctx.session.get (or a failed lookup) keep the previous monitor behavior.
 */
async function sessionIsChild(ctx: Rec, sessionID: string): Promise<boolean> {
  if (!sessionID || typeof ctx?.session?.get !== "function") return false
  try {
    const res = await ctx.session.get({ sessionID })
    const info =
      res && typeof res === "object" && (res as Rec).info && typeof (res as Rec).info === "object"
        ? (res as Rec).info
        : res
    return Boolean((info as Rec)?.parentID)
  } catch {
    return false
  }
}

async function onShellOutput(ctx: Rec, log: (m: string) => void, entry: ShellEntry): Promise<void> {
  if (entry.terminal || entry.outputTriggered) return
  entry.outputTriggered = true
  stopShellObservation(entry)
  const excerpt = await readShellExcerpt(entry.file)
  if (entry.terminal) return
  entry.lastExcerpt = excerpt
  if (entry.foreground) {
    const resolve = entry.outputResolve
    entry.outputResolve = undefined
    if (resolve) {
      try { resolve({ entry, info: entry.info, excerpt }) } catch { /* waiter gone */ }
    }
    return
  }
  if (entry.notified) return
  entry.notified = true
  await sendShellSynthetic(ctx, log, {
    sessionID: entry.sessionID,
    text: shellNoticeText(entry.info, "output", excerpt),
    description: SHELL_NOTICE_DESC,
    metadata: { harnessShell: entry.id, trigger: "output" },
  })
}

async function startShellObservation(ctx: Rec, log: (m: string) => void, entry: ShellEntry): Promise<void> {
  const file = entry.file
  if (!file || entry.terminal || entry.outputTriggered) return
  let fs: any
  let fsp: any
  let path: any
  try {
    ;[fs, fsp, path] = await Promise.all([
      import("node:fs"),
      import("node:fs/promises"),
      import("node:path"),
    ])
  } catch (e) {
    log(`shell monitor fs unavailable: ${short(e)}`)
    return
  }
  if (entry.terminal || entry.outputTriggered) return
  let fileExists = false
  let initialSize = 0
  try {
    const st = await fsp.stat(file)
    fileExists = true
    initialSize = Number(st?.size ?? 0) || 0
  } catch {
    fileExists = false
  }
  if (entry.terminal || entry.outputTriggered) return
  if (initialSize > 0) {
    await onShellOutput(ctx, log, entry)
    return
  }
  let checking = false
  const check = async (): Promise<void> => {
    if (entry.terminal || entry.outputTriggered || checking) return
    checking = true
    try {
      const st = await fsp.stat(file)
      if (Number(st?.size ?? 0) > 0) await onShellOutput(ctx, log, entry)
    } catch {
      /* file may not exist yet (ENOENT) */
    } finally {
      checking = false
    }
  }
  try {
    const timer = setInterval(() => { void check() }, SHELL_OUTPUT_POLL_MS)
    if (timer && typeof (timer as any).unref === "function") (timer as any).unref()
    entry.pollTimer = timer
  } catch {
    /* poll fallback is best-effort */
  }
  try {
    const target = fileExists ? file : path.dirname(file)
    const watcher = fs.watch(target, () => { void check() })
    if (watcher && typeof watcher.on === "function") watcher.on("error", () => {})
    entry.watcher = watcher
  } catch {
    /* parent directory may not exist yet; poll fallback still observes size */
  }
  // Close the stat→watch window: output can land before the watcher attaches.
  void check()
}

function onShellCreated(ctx: Rec, log: (m: string) => void, data: Rec): void {
  const info: Rec | undefined = data?.info
  if (!info || typeof info !== "object") return
  const id = String(info.id ?? "").trim()
  if (!id) return
  const metadata: Rec = info.metadata && typeof info.metadata === "object" ? info.metadata : {}
  const sessionID = String(metadata.sessionID ?? "")
  const callID = String(metadata.callID ?? "")
  const command = String(info.command ?? "")
  const pending = matchShellPending(sessionID, callID, command)
  if (!pending) return
  pending.correlated = true
  const entry: ShellEntry = {
    id,
    info,
    file: String(info.file ?? ""),
    sessionID: pending.sessionID,
    callID: callID || pending.callID,
    command: pending.command || command,
    mode: pending.mode,
    foreground: pending.mode === "foreground",
    notified: false,
    outputTriggered: false,
    earlyReturned: false,
    terminal: false,
    terminalNoticeSent: false,
    lastExcerpt: "",
    outputResolve: pending.resolveOutput,
  }
  pending.entry = entry
  unregisterShellPending(pending)
  addShellEntry(entry)
  void startShellObservation(ctx, log, entry).catch((e) => {
    log(`shell monitor observation failed: ${short(e)}`)
  })
}

async function onShellExited(ctx: Rec, log: (m: string) => void, data: Rec): Promise<void> {
  const id = String(data?.id ?? "")
  if (!id) return
  const entry = shellEntries.get(id)
  if (!entry) return
  stopShellObservation(entry)
  const exit = data?.exit !== undefined ? data.exit : entry.info?.exit
  const status = String(data?.status || "exited")
  entry.info = {
    ...entry.info,
    status,
    ...(exit !== undefined ? { exit } : {}),
    time: { ...(entry.info?.time ?? {}), completed: Date.now() },
  }
  entry.terminal = true
  entry.outputResolve = undefined
  if (entry.foreground && entry.earlyReturned && !entry.terminalNoticeSent && entry.sessionID) {
    entry.terminalNoticeSent = true
    let excerpt = await readShellExcerpt(entry.file)
    if (!excerpt) excerpt = entry.lastExcerpt
    const kind = shellExitIsError(exit, status) ? "error" : "done"
    await sendShellSynthetic(ctx, log, {
      sessionID: entry.sessionID,
      text: shellNoticeText(entry.info, kind, excerpt),
      description: SHELL_NOTICE_DESC,
      metadata: { harnessShell: id, trigger: "exit", exit: exit ?? null, status },
    })
  }
  dropShellEntry(entry)
}

async function onShellDeleted(ctx: Rec, log: (m: string) => void, data: Rec): Promise<void> {
  const id = String(data?.id ?? "")
  if (!id) return
  const entry = shellEntries.get(id)
  if (!entry) return
  stopShellObservation(entry)
  const prevStatus = String(entry.info?.status ?? "")
  const status = prevStatus && prevStatus !== "running" ? prevStatus : "killed"
  const exit = entry.info?.exit
  entry.info = { ...entry.info, status, ...(exit !== undefined ? { exit } : {}) }
  entry.terminal = true
  entry.outputResolve = undefined
  if (entry.foreground && entry.earlyReturned && !entry.terminalNoticeSent && entry.sessionID) {
    entry.terminalNoticeSent = true
    const kind = shellExitIsError(exit, status) ? "error" : "done"
    await sendShellSynthetic(ctx, log, {
      sessionID: entry.sessionID,
      text: shellNoticeText(entry.info, kind, entry.lastExcerpt),
      description: SHELL_NOTICE_DESC,
      metadata: { harnessShell: id, trigger: "exit", exit: exit ?? null, status },
    })
  }
  dropShellEntry(entry)
}

async function applyShellEvent(ctx: Rec, log: (m: string) => void, event: Rec): Promise<void> {
  const type = String(event?.type ?? "")
  const data: Rec = event?.data && typeof event.data === "object" ? event.data : (event ?? {})
  if (type === "shell.created") return onShellCreated(ctx, log, data)
  if (type === "shell.exited") return onShellExited(ctx, log, data)
  if (type === "shell.deleted") return onShellDeleted(ctx, log, data)
}

function subscribeShellMonitor(ctx: Rec, log: (m: string) => void): boolean {
  try {
    if (typeof ctx?.event?.subscribe !== "function") return false
    const controller = new AbortController()
    const stream = ctx.event.subscribe({
      types: ["shell.created", "shell.exited", "shell.deleted"],
      signal: controller.signal,
    })
    const consume = async (iterable: any): Promise<void> => {
      if (!iterable) return
      const resolved = typeof iterable.then === "function" ? await iterable : iterable
      if (!resolved) return
      if (
        typeof resolved[Symbol.asyncIterator] !== "function" &&
        typeof resolved[Symbol.iterator] !== "function"
      ) return
      for await (const event of resolved) {
        try {
          await applyShellEvent(ctx, log, event)
        } catch (e) {
          log(`shell monitor event failed: ${short(e)}`)
        }
      }
    }
    void consume(stream).catch((e: unknown) => {
      log(`shell monitor subscription ended: ${short(e)}`)
    })
    return true
  } catch (e) {
    log(`shell monitor subscription failed: ${short(e)}`)
    return false
  }
}

async function installShellMonitorTool(ctx: Rec, log: (m: string) => void): Promise<boolean> {
  try {
    if (typeof ctx?.tool?.transform !== "function") return false
    await ctx.tool.transform((editor: Rec) => {
      try {
        if (typeof editor?.update !== "function") return
        editor.update("shell", (tool: Rec) => {
          if (!tool || typeof tool !== "object") return
          const orig = tool.execute
          if (typeof orig !== "function") return
          tool.execute = async (input: Rec, context?: Rec) => {
            let patched: { input: Rec; monitor: "foreground" | "background" | "skip" }
            try {
              patched = shellTimeoutPatch(input, context)
            } catch (e) {
              log(`shell monitor timeout patch failed: ${short(e)}`)
              return orig(input, context)
            }
            if (patched.monitor === "skip") return orig(input, context)
            const patchedInput = patched.input
            const mode = patched.monitor

            let sessionID = ""
            let callID = ""
            let contextCallID = ""
            let command = ""
            let triggerResolve: ((hit: ShellOutputHit) => void) | undefined
            let triggerPromise: Promise<ShellOutputHit> | undefined
            let pending: ShellPending | undefined
            try {
              sessionID = String(context?.sessionID ?? "")
              callID = String(context?.id ?? context?.callID ?? "")
              contextCallID = String(context?.callID ?? context?.id ?? "")
              command = String(input?.command ?? "")
              if (!sessionID) return orig(patchedInput, context)
              // Subagent (child) sessions are never monitored: after the
              // subagent finishes, a late synthetic would wake it again. Keep
              // the unbounded timeout so the child waits for its own shell.
              if (await sessionIsChild(ctx, sessionID)) return orig(patchedInput, context)
              if (mode === "foreground") {
                triggerPromise = new Promise((resolve) => { triggerResolve = resolve })
              }
              pending = {
                sessionID,
                callID,
                contextCallID,
                command,
                mode,
                correlated: false,
                removed: false,
                resolveOutput: triggerResolve,
                createdAt: Date.now(),
              }
              registerShellPending(pending)
            } catch (e) {
              log(`shell monitor registration failed: ${short(e)}`)
              unregisterShellPending(pending)
              return orig(patchedInput, context)
            }

            if (mode === "background") {
              try {
                const result = await Promise.resolve().then(() => orig(patchedInput, context))
                if (pending && !pending.correlated) {
                  const shellID = result?.output?.shellID ?? result?.metadata?.shellID ?? result?.shellID
                  if (!shellID) unregisterShellPending(pending)
                }
                return result
              } catch (e) {
                unregisterShellPending(pending)
                if (pending?.entry) dropShellEntry(pending.entry)
                throw e
              }
            }

            const origPromise = Promise.resolve().then(() => orig(patchedInput, context))
            const triggerP = triggerPromise as Promise<ShellOutputHit>
            const winner = await Promise.race([
              origPromise.then(
                (v) => ({ kind: "orig" as const, ok: true as const, v }),
                (e) => ({ kind: "orig" as const, ok: false as const, e }),
              ),
              triggerP.then((t) => ({ kind: "trigger" as const, t })),
            ])
            if (winner.kind === "orig") {
              unregisterShellPending(pending)
              if (pending?.entry) dropShellEntry(pending.entry)
              if (!winner.ok) throw winner.e
              return winner.v
            }
            const hit = winner.t
            const settled = await (async () => {
              let graceTimer: any
              try {
                return await Promise.race([
                  origPromise.then(
                    (v) => ({ ok: true as const, v }),
                    (e) => ({ ok: false as const, e }),
                  ),
                  new Promise<{ kind: "grace" }>((resolve) => {
                    graceTimer = setTimeout(() => resolve({ kind: "grace" }), SHELL_OUTPUT_GRACE_MS)
                    if (graceTimer && typeof graceTimer.unref === "function") graceTimer.unref()
                  }),
                ])
              } finally {
                if (graceTimer) {
                  try { clearTimeout(graceTimer) } catch { /* already fired */ }
                }
              }
            })()
            if ("ok" in settled) {
              unregisterShellPending(pending)
              if (pending?.entry) dropShellEntry(pending.entry)
              if (!settled.ok) throw settled.e
              return settled.v
            }
            // Grace elapsed: return an early running result; the original
            // promise keeps running and its exit drives the terminal synthetic.
            unregisterShellPending(pending)
            origPromise.catch(() => {})
            try {
              const entry = hit.entry
              if (entry) {
                if (entry.terminal) {
                  dropShellEntry(entry)
                  const kind = shellExitIsError(entry.info?.exit, entry.info?.status) ? "error" : "done"
                  let excerpt = await readShellExcerpt(entry.file)
                  if (!excerpt) excerpt = entry.lastExcerpt || hit.excerpt
                  return shellResultWithOutput(entry.info, kind, excerpt)
                }
                entry.earlyReturned = true
              }
              return shellResultWithOutput(hit.info, "output", hit.excerpt)
            } catch (e) {
              log(`shell monitor early return failed: ${short(e)}`)
              return await origPromise
            }
          }
        })
      } catch (e) {
        log(`shell monitor tool transform failed: ${short(e)}`)
      }
    })
    return true
  } catch (e) {
    log(`shell monitor tool transform failed: ${short(e)}`)
    return false
  }
}

function workerName(input: Rec): string {
  for (const k of ["description", "prompt", "agent", "subagent_type", "category"]) {
    const v = String(input?.[k] ?? "").replace(/\s+/g, " ").trim()
    if (v) return v.slice(0, 80)
  }
  return "subagent"
}

function workerId(event: Rec): string {
  const id = String(event?.id ?? event?.callID ?? "")
  if (id) return id.slice(0, 80)
  return `${Date.now()}-${Math.floor(Math.random() * 1e6)}`
}

async function workerStarted(projectDir: string, event: Rec): Promise<void> {
  try {
    if (!WORKER_TOOLS.has(String(event?.tool ?? ""))) return
    const input = ((event?.input ?? {}) as Rec) ?? {}
    const db = await memDb(projectDir)
    if (!db) return
    try {
      db.run(
        "INSERT OR IGNORE INTO workers(id,session,name,category,model,status,cost,updated) VALUES(?,?,?,?,?,?,?,?)",
        workerId(event),
        String(event?.sessionID ?? ""),
        workerName(input),
        String(input?.agent ?? input?.subagent_type ?? input?.category ?? ""),
        String(input?.model ?? ""),
        "queued",
        0,
        Math.floor(Date.now() / 1000),
      )
      // Every touch of the table reconciles: an aborted call never fires
      // execute.after, so its row would
      // otherwise claim `queued` — and count as active — forever.
      sweepStaleWorkers(db, (await memoryConfig(projectDir)).workerTimeoutS)
    } finally {
      try {
        db.close()
      } catch {
        /* already closed */
      }
    }
  } catch {
    /* never break tool execution */
  }
}

/**
 * The child session a `subagent` call owns. opencode 2.3 returns immediately
 * with this id in the tool result; a continue call passes it as `input.sessionID`
 * instead. Older/foreground hosts name no child, so the call itself is terminal.
 */
function childSessionId(event: Rec): string {
  const id = (value: unknown): string => {
    const v = String(value ?? "").trim()
    return /^ses_[A-Za-z0-9]+$/.test(v) ? v : ""
  }
  const input = (event?.input ?? {}) as Rec
  const explicit = id(input?.sessionID)
  if (explicit) return explicit
  const meta = (event?.result?.metadata ?? event?.metadata ?? {}) as Rec
  for (const key of ["sessionID", "sessionId", "childSessionID"]) {
    const found = id(meta?.[key])
    if (found) return found
  }
  const content = event?.result?.content
  if (Array.isArray(content)) {
    for (const part of content) {
      const m = String(part?.text ?? "").match(/\bses_[A-Za-z0-9]+\b/)
      if (m) return m[0]
    }
  }
  const m = String(content ?? "").match(/\bses_[A-Za-z0-9]+\b/)
  return m ? m[0] : ""
}

/**
 * Finish one worker row and record the durable outcome. Called when the tool
 * call itself completes (no child), or after the background child reports idle
 * (v2.3), so a row never claims `done` while its child is still working.
 */
async function finishWorkerRow(projectDir: string, id: string, status: string, event: Rec): Promise<void> {
  const db = await memDb(projectDir)
  if (!db) return
  try {
    db.run(
      "UPDATE workers SET status=?, updated=? WHERE id=? AND status IN ('queued','running')",
      status,
      Math.floor(Date.now() / 1000),
      id,
    )
    sweepStaleWorkers(db, (await memoryConfig(projectDir)).workerTimeoutS)
    // Fusion: a finished subagent is a verified outcome (unlike the context
    // hook, which only ever writes `progress`), so it also drops one memory
    // note through the existing writer — done→done, error→blocked. Same
    // guarantees: opt-out honored, secrets refused, dupe-checked (a repeat
    // fire for the same call writes the identical text, which the writer
    // drops), capped. Never breaks tool execution.
    try {
      const row = db.query("SELECT name, session FROM workers WHERE id=?").get(id) as any
      const wname = String(row?.name ?? event?.input?.description ?? "").replace(/\s+/g, " ").trim().slice(0, 80)
      const wsession = String(row?.session ?? event?.sessionID ?? id).slice(0, 24)
      const noteStatus = status === "done" ? "done" : "blocked"
      const noteVerb = status === "timeout" ? "timed out" : status === "error" ? "errored" : "finished"
      const note = `${noteStatus} [${wsession}]: worker ${wname || "subagent"} ${noteVerb}`
      if (note && !memSecret(note)) {
        const cfg = await memoryConfig(projectDir)
        if (cfg.enabled) memSaveFact(db, note, "progress", cfg.maxFacts)
      }
    } catch {
      /* memory note best-effort; the worker row above is the record */
    }
  } finally {
    try {
      db.close()
    } catch {
      /* already closed */
    }
  }
}

async function workerFinished(ctx: Rec, projectDir: string, event: Rec): Promise<void> {
  try {
    if (!WORKER_TOOLS.has(String(event?.tool ?? ""))) return
    const id = String(event?.id ?? event?.callID ?? "")
    if (!id) return
    const failed = event?.status === "error"
    // v2.3 subagents are background: the call returns at once, the child keeps
    // working, and its report arrives later. Keep the row running against the
    // child session until that report lands (native job events in v2.6.7, or
    // the ctx.session.wait fallback on older hosts), else the panel would say
    // `done` while the worker is still spending tokens.
    const child = failed ? "" : childSessionId(event)
    const nativeWatch = Boolean(child) && NATIVE_JOBS_ACTIVE
    const canWatch = Boolean(child) && typeof ctx?.session?.wait === "function"
    if (nativeWatch || canWatch) {
      const db = await memDb(projectDir)
      if (db) {
        try {
          db.run(
            "UPDATE workers SET status='running', child=?, updated=? WHERE id=? AND status IN ('queued','running')",
            child,
            Math.floor(Date.now() / 1000),
            id,
          )
          sweepStaleWorkers(db, (await memoryConfig(projectDir)).workerTimeoutS)
        } finally {
          try {
            db.close()
          } catch {
            /* already closed */
          }
        }
      }
      if (nativeWatch) {
        // A job event can beat execute.after; apply its terminal status now.
        const pending = pendingJobs.get(child)
        if (pending) {
          pendingJobs.delete(child)
          if (pending === "done" || pending === "error") {
            await finishWorkerRow(projectDir, id, pending, event)
          }
        }
        return
      }
      // Detached on purpose: awaiting here would turn the background subagent
      // call back into a foreground one and stall the parent's next step.
      // Bound the wait: a lost/hung child must not leave the row `running`
      // forever after the in-memory waiter is gone. On timeout the row flips
      // to `timeout`, the terminal state the old pool writes.
      void (async () => {
        let status = "done"
        let timer: ReturnType<typeof setTimeout> | null = null
        try {
          const timeoutS = (await memoryConfig(projectDir)).workerTimeoutS || WORKER_TIMEOUT_DEFAULT_S
          const timeoutMs = Math.max(1, Math.floor(Number(timeoutS) || WORKER_TIMEOUT_DEFAULT_S)) * 1000
          const outcome = await Promise.race([
            Promise.resolve(ctx.session.wait({ sessionID: child })).then(() => "done"),
            new Promise<string>((resolve) => {
              timer = setTimeout(() => resolve("timeout"), timeoutMs)
            }),
          ])
          status = outcome
        } catch {
          status = "error"
        } finally {
          if (timer !== null) clearTimeout(timer)
        }
        await finishWorkerRow(projectDir, id, status, event)
      })()
      return
    }
    await finishWorkerRow(projectDir, id, failed ? "error" : "done", event)
  } catch {
    /* never break tool execution */
  }
}

// A shell command that hardcodes a system temp dir defeats TMPDIR: the model
// typed `/tmp/opencode/scratchpad` and the OS wrote there. opencode's `shell`
// tool executes the SAME input object the execute.before hook received, so
// editing it in place rewrites where the command works (the exact mechanism
// the execute.after condensing already relies on). The project's `.opencode/
// temp/` is the one place scratch belongs — inside the work directory that
// checkpoints and the test reaper cover; /tmp is nobody's.
const SYSTEM_TEMP_RE = /(^|[^\w./-])(\/tmp|\/var\/tmp)(?=$|[^\w.-])/g
const SHELL_TOOLS = new Set(["shell", "bash"])

function redirectSystemTemp(event: Rec, tempRoot: string, log: (m: string) => void): void {
  if (!tempRoot) return
  if (!SHELL_TOOLS.has(String(event?.tool ?? ""))) return
  const input = event?.input as Rec | undefined
  if (!input || typeof input.command !== "string") return
  const command: string = input.command
  if (!command.includes("/tmp")) return
  // `/tmpfile` is a name, not the temp dir — the regex boundaries keep it whole.
  // ponytail: a project path with whitespace would split into two shell words,
  // so such a project stays on TMPDIR confinement only (quote the token then).
  if (/\s/.test(tempRoot)) return
  const rewritten = command.replace(SYSTEM_TEMP_RE, (_m: string, pre: string) => pre + tempRoot)
  if (rewritten === command) return
  input.command = rewritten
  log(`temp redirected: ${command.slice(0, 100)}`)
}

// B3 manage gate: every mutating action (and anything targeting the user's
// global config) is confirm-gated; names/commands/urls are validated before a
// subprocess is spawned so a model-facing string cannot smuggle argv flags.
const MANAGE_ACTIONS: Record<string, string[]> = {
  mcp: ["list", "add", "remove", "prune"],
  plugin: ["status", "path", "install", "uninstall"],
  agents: ["list", "status", "install", "uninstall"],
  skills: ["list", "remove"],
}
const MANAGE_MUTATIONS: Record<string, string[]> = {
  mcp: ["add", "remove", "prune"],
  plugin: ["install", "uninstall"],
  agents: ["install", "uninstall"],
  skills: ["remove"],
}
// Actions whose CLI honors --dry-run without mutating. Other mutating actions
// preview locally so `dry_run` can never fall through to a real write.
const MANAGE_CLI_DRY_RUN: Record<string, string[]> = {
  mcp: ["prune"],
  skills: ["remove"],
}
const MANAGE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/
const MANAGE_CTRL_RE = /[\x00-\x1f\x7f]/
const AGENT_REACH_CHANNEL_RE = /^[a-z][a-z0-9-]*$/
const AGENT_REACH_ACTIONS = ["channels", "version", "read", "search"] as const

function manageAreaAction(input: Rec): { area: string; action: string; name: string; command: string; url: string } {
  return {
    area: String(input?.area ?? "").trim().toLowerCase(),
    action: String(input?.action ?? "").trim().toLowerCase(),
    name: String(input?.name ?? "").trim(),
    command: String(input?.command ?? "").trim(),
    url: String(input?.url ?? "").trim(),
  }
}

export function manageNeedsConfirm(input: Rec): boolean {
  const { area, action } = manageAreaAction(input)
  if (input?.global === true) return true
  return (MANAGE_MUTATIONS[area] ?? []).includes(action)
}

function validManageUrl(url: string): boolean {
  if (!url || url.startsWith("-") || MANAGE_CTRL_RE.test(url)) return false
  try {
    const parsed = new URL(url)
    return (parsed.protocol === "http:" || parsed.protocol === "https:") && Boolean(parsed.hostname)
  } catch {
    return false
  }
}

export function manageValidationError(input: Rec): string {
  const { area, action, name, command, url } = manageAreaAction(input)
  if (!MANAGE_ACTIONS[area]) {
    return `manage: unknown area ${area || "(none)"} — use mcp|plugin|agents|skills`
  }
  if (!MANAGE_ACTIONS[area].includes(action)) {
    return `manage: ${area} has no action ${action || "(none)"} — use ${MANAGE_ACTIONS[area].join("|")}`
  }
  if (name && (MANAGE_CTRL_RE.test(name) || name.startsWith("-") || !MANAGE_NAME_RE.test(name))) {
    return `manage: invalid name ${JSON.stringify(name)}: use letters, digits, . _ - (max 64, no leading dash)`
  }
  const needsName = (area === "mcp" && (action === "add" || action === "remove")) ||
    (area === "skills" && action === "remove")
  if (needsName && !name) return `manage: ${area} ${action} needs a name`
  if (area === "mcp" && action === "add") {
    if (!command && !url) return "manage: mcp add needs `command` (local) or `url` (remote)"
    if (command && url) return "manage: mcp add takes exactly one of `command` (local) or `url` (remote)"
    if (command && (MANAGE_CTRL_RE.test(command) || command.startsWith("-"))) {
      return "manage: mcp add command must not contain control characters or start with '-'"
    }
    if (url && !validManageUrl(url)) {
      return `manage: invalid MCP url ${JSON.stringify(url)}: use http:// or https:// with no leading '-'`
    }
  }
  return ""
}

/**
 * Validate the model-facing `agent_reach` tool input and build the argv for
 * the optional Agent-Reach CLI without a shell. Only read-only actions are
 * exposed; management/login/update verbs are never accepted. Rejecting values
 * that start with '-' stops argv flag smuggling before a process is spawned.
 */
export function agentReachArgv(input: Rec): { ok: true; argv: string[] } | { ok: false; error: string } {
  const fail = (error: string) => ({ ok: false as const, error })
  if (!input || typeof input !== "object" || Array.isArray(input)) {
    return fail("agent_reach needs an action object")
  }
  const rawAction = input.action
  if (typeof rawAction !== "string") return fail("agent_reach needs an action")
  const action = rawAction.trim()
  if (action.startsWith("-")) return fail("agent_reach: values must not start with '-'")
  if (!(AGENT_REACH_ACTIONS as readonly string[]).includes(action)) {
    return fail("agent_reach: only read-only actions channels|version|read|search are allowed")
  }
  if (action === "channels") return { ok: true, argv: ["agent-reach", "channels"] }
  if (action === "version") return { ok: true, argv: ["agent-reach", "version"] }
  if (action === "read") {
    if (typeof input.url !== "string") return fail("agent_reach read needs a url")
    const raw = input.url
    const url = raw.trim()
    if (!url) return fail("agent_reach read needs a url")
    if (raw.startsWith("-") || url.startsWith("-")) {
      return fail("agent_reach: values must not start with '-'")
    }
    if (MANAGE_CTRL_RE.test(url)) return fail("agent_reach: url must not contain control characters")
    let parsed: URL
    try {
      parsed = new URL(url)
    } catch {
      return fail("agent_reach read url must be a valid http:// or https:// URL")
    }
    if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || !parsed.hostname) {
      return fail("agent_reach read url must be a valid http:// or https:// URL")
    }
    return { ok: true, argv: ["agent-reach", "read", url] }
  }
  // action === "search"
  if (typeof input.channel !== "string") return fail("agent_reach search needs a channel")
  const rawChannel = input.channel
  const channel = rawChannel.trim()
  if (!channel) return fail("agent_reach search needs a channel")
  if (rawChannel.startsWith("-") || channel.startsWith("-")) {
    return fail("agent_reach: values must not start with '-'")
  }
  if (!AGENT_REACH_CHANNEL_RE.test(channel)) {
    return fail("agent_reach: invalid channel (use lowercase letters, digits and hyphens, starting with a letter)")
  }
  if (typeof input.query !== "string") return fail("agent_reach search needs a non-empty query")
  const rawQuery = input.query
  const query = rawQuery.trim()
  if (!query) return fail("agent_reach search needs a non-empty query")
  if (rawQuery.startsWith("-") || query.startsWith("-")) {
    return fail("agent_reach: values must not start with '-'")
  }
  if (MANAGE_CTRL_RE.test(query)) return fail("agent_reach: query must not contain control characters")
  const argv = ["agent-reach", channel, "search", query]
  if (input.limit !== undefined) {
    if (typeof input.limit !== "number" || !Number.isInteger(input.limit) || input.limit < 1 || input.limit > 20) {
      return fail("agent_reach: limit must be an integer from 1 to 20")
    }
    argv.push("--limit", String(input.limit))
  }
  return { ok: true, argv }
}

/**
 * Pure gate for `ctx.permission.hook("evaluate")`: returns the candidate
 * shell commands only when the host asked for a single simple command per
 * resource (or several simple commands), else null. Shell operators,
 * substitutions, redirects and grouping are left to the host's scanner/ask
 * path; the risk classifier decides only what it can see whole.
 */
export function permissionShellCandidates(action: unknown, decision: unknown, resources: unknown): string[] | null {
  if (action !== "shell" || decision !== "ask") return null
  if (!Array.isArray(resources) || resources.length === 0) return null
  const out: string[] = []
  for (const raw of resources) {
    if (typeof raw !== "string") return null
    const cmd = raw.trim()
    if (!cmd || cmd.length > 2000) return null
    if (/[;&|`<>(){}\n\r]|\$\(/.test(cmd)) return null
    out.push(cmd)
  }
  return out
}

let modelsStatusCache: { key: string; at: number; text: string } | null = null
const MODELS_STATUS_CACHE_MS = 30_000

const HarnessPlugin = {
  // the loader requires a non-empty string id
  id: "harness",

  async setup(ctx: Rec) {
    const log = (m: string) => console.error(`[harness] ${m}`)
    const directory: string = ctx?.location?.directory || process.cwd()

    // Scope first: in a project that never opted in, the plugin must not
    // replace the default agent, seed skills, register tools or write state.
    // `harness plugin enable` writes .opencode/harness.jsonc here.
    const gate = await pluginGate(directory)
    if (!gate.active) {
      log(`inactive (${gate.why}); run \`harness plugin enable\` in ${directory}`)
      return
    }

    // Native side channels (opencode v2.6.7+): experimental.automation owns
    // the autosync timer, and ctx.event.subscribe observes background Job.Info
    // updates. Both are feature-detected: an older host keeps the context-hook
    // autosync and the detached ctx.session.wait worker fallback.
    let nativeAutomations = false
    const automationApi = ctx?.experimental?.automation
    if (
      typeof automationApi?.create === "function" &&
      typeof automationApi?.list === "function" &&
      typeof automationApi?.delete === "function"
    ) {
      nativeAutomations = true
      try {
        await ensureNativeAutomations(ctx, directory, log)
      } catch (e) {
        log(`native autosync failed: ${short(e)}`)
      }
    }
    NATIVE_JOBS_ACTIVE = false
    if (subscribeNativeJobs(ctx, directory, log)) NATIVE_JOBS_ACTIVE = true

    // Shell execution monitor (7c): gated on the whole v2.6.7+ surface so
    // older hosts/tests without event+synthetic+tool.transform see no extra
    // subscription or transform. Failures stay inside the monitor.
    if (
      typeof ctx?.event?.subscribe === "function" &&
      typeof ctx?.session?.synthetic === "function" &&
      typeof ctx?.tool?.transform === "function"
    ) {
      try {
        if (subscribeShellMonitor(ctx, log)) {
          try {
            await installShellMonitorTool(ctx, log)
          } catch (e) {
            log(`shell monitor tool install failed: ${short(e)}`)
          }
        }
      } catch (e) {
        log(`shell monitor setup failed: ${short(e)}`)
      }
    }

    // Secret Broker: load user config, fail-open
    try {
      const secretCfg = await loadSecretsConfig()
      SECRETS_ENABLED = secretCfg.enabled
      SECRETS_EXEC_ENABLED = secretCfg.execEnabled
    } catch {
      SECRETS_ENABLED = true
      SECRETS_EXEC_ENABLED = true
    }

    // 0. Temp confinement: everything this process tree creates as "temp" —
    //    bun/node JIT caches, LSP server scratch, browsers, and every tool the
    //    agents run — lands under THIS PROJECT's .opencode/temp/, not the
    //    system temp, where it used to pile up unmanaged (bun's *.so drops,
    //    fixture dirs, screenshots). A prompt rule only ASKS agents for this;
    //    env vars are what enforce it — children inherit TMPDIR at spawn, and
    //    bun/node re-read it per call — and a command that hardcodes a system
    //    temp path is rewritten before it runs by the execute.before hook
    //    (section 7). Best-effort by design: a read-only project dir degrades
    //    to the system temp, never a failed activation.
    let tempRoot = ""
    try {
      const { mkdirSync } = await import("node:fs")
      const { join } = await import("node:path")
      const scratch = join(directory, ".opencode", "temp")
      mkdirSync(scratch, { recursive: true })
      tempRoot = scratch
      process.env.TMPDIR = scratch
      process.env.TMP = scratch
      process.env.TEMP = scratch
      log(`temp confined to ${scratch}`)
    } catch (e) {
      log(`temp confinement skipped: ${short(e)}`)
    }

    // 1. Runtime default: opencode discovers the harness-* agents from native
    //    markdown files, and this transform makes the orchestrator the active
    //    default for a session without writing anything to opencode.json.
    try {
      if (typeof ctx?.agent?.transform !== "function") throw new Error("ctx.agent.transform unavailable")
      const wanted = String(process.env.HARNESS_DEFAULT_AGENT || "harness-orchestrator").trim()
      if (wanted) {
        await ctx.agent.transform((editor: Rec) => {
          try {
            if (typeof editor?.default === "function") editor.default(wanted)
          } catch (e) {
            log(`default agent set skipped: ${short(e)}`)
          }
        })
      }
    } catch (e) {
      log(`default agent transform failed: ${short(e)}`)
    }

    // 1b. Permission review (opencode v2.6.7+): a read-only or low-risk
    //     project-local shell command missing from the generated allowlist,
    //     or env-prefixed so the agent's anchored rule cannot match
    //     (`HARNESS_MOCK=1 python -m pytest`), still asks. Settle those ask
    //     decisions with the same risk.py classifier: only single simple
    //     commands whose verdict is `ask: false` move to allow. An explicit
    //     deny never reaches this hook; compound/destructive/elevated-ask
    //     commands stay ask.
    try {
      if (typeof ctx?.permission?.hook !== "function") throw new Error("ctx.permission.hook unavailable")
      const verdicts = new Map<string, boolean>()
      await ctx.permission.hook("evaluate", async (event: Rec) => {
        try {
          if (!event || event.action !== "shell" || event.effect !== "ask") return
          const cmds = permissionShellCandidates(event.action, event.effect, event.resources)
          if (!cmds) return
          for (const cmd of cmds) {
            let ok = verdicts.get(cmd)
            if (ok === undefined) {
              const res = await run(
                [await harnessPython(), "-P", "-m", "harness", "--root", directory,
                 "risk", "check", cmd, "--kind", "shell", "--json"], undefined, 5000)
              let parsed: Rec | null = null
              try { parsed = JSON.parse(res.text) } catch { parsed = null }
              if (!parsed) return
              ok = Boolean(res.ok && parsed.ask === false && parsed.risk !== "destructive")
              if (verdicts.size >= 500) verdicts.clear()
              verdicts.set(cmd, ok)
            }
            if (!ok) return
          }
          event.effect = "allow"
        } catch {
          /* fail closed: an unreviewed decision stays ask */
        }
      })
    } catch (e) {
      log(`permission hook failed: ${short(e)}`)
    }

    // 2. Seed the bundled skills into opencode's skill store so they are
    //    loadable (by id) without hand-editing opencode.json.
    try {
      // guarded: a future host that renames/removes this API degrades to a log
      if (typeof ctx?.skill?.transform !== "function") throw new Error("ctx.skill.transform unavailable")
      const seeds = await seedSkills(directory)
      if (seeds.length) {
        await ctx.skill.transform((editor: Rec) => {
          const current = Array.isArray(editor?.list?.()) ? editor.list() : []
          const known = new Set<string>()
          const knownPaths = new Set<string>()
          for (const s of current) {
            const key = skillKey(s)
            if (key) known.add(key)
            const p = String(s?.path ?? "")
            if (p) knownPaths.add(p)
          }
          for (const s of seeds) {
            const key = skillKey(s)
            // Same skill, different spelling: the host advertises `ponytail`
            // from its own directory while the seed is `harness-ponytail`, and
            // registering it again listed every host skill twice. Matching the
            // file itself catches a frontmatter name that differs from the id.
            if ((key && known.has(key)) || knownPaths.has(String(s?.path ?? ""))) continue
            if (key) known.add(key)
            try {
              editor.add(s)
            } catch (e) {
              log(`skill skipped ${s.id}: ${short(e)}`)
            }
          }
        })
      }
    } catch (e) {
      log(`skill seeding failed: ${short(e)}`)
    }

    // 3. Native tools (no MCP hop): skills + memory read straight off disk.
    //    codemode:false is what makes a tool DIRECT (visible in the model's
    //    tool list); the v2 default puts a tool in the Code Mode catalog only,
    //    where it is reachable as `tools.<name>()` inside `execute` and calls
    //    by name fail with "No tool named … is currently available".
    const direct = { codemode: false }
    try {
      // guarded: one failing editor.add skips only that tool, not all three
      if (typeof ctx?.tool?.transform !== "function") throw new Error("ctx.tool.transform unavailable")
      await ctx.tool.transform((editor: Rec) => {
        const add = (t: Rec) => {
          try {
            editor.add(t)
          } catch (e) {
            log(`tool skipped ${t.name}: ${short(e)}`)
          }
        }
        add({
          name: "skills_list",
          description:
            "List the skills available in this session (id + when-to-use). Call before skill_view. " +
            "Pass `query` with the task text to rank the list: likely skills come first.",
          input: {
            type: "object",
            properties: {
              query: { type: "string", description: "Optional task text; ranks the likely skills first." },
            },
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec) => {
            let listed: any = null
            let items: Rec[] = []
            try {
              listed = await ctx.skill.list()
              items = asSkills(listed)
            } catch {
              items = []
            }
            if (!items.length) items = await seedSkills(directory)
            // One entry per skill: a host-advertised skill and its harness seed
            // were two rows with the same body and different ids.
            items = dedupeSkills(items)
            const query = String(input?.query ?? "").trim()
            const ranked = query ? matchSkills(items, query) : []
            // matchSkills spreads each skill into a new object, so ranking by
            // object identity appended every match a second time: list the
            // matched ids once, then everything else.
            const rankedIds = new Set(ranked.map((s: Rec) => String(s.id ?? s.name ?? "")))
            const order = orderSkills(items, ranked)
            const likely = ranked.length
              ? `likely for this task: ${ranked.map((s: Rec) => s.id ?? s.name).join(", ")}\n`
              : ""
            const text = order
              .map((s: Rec) => `${rankedIds.has(String(s.id ?? s.name ?? "")) ? "◆" : "-"} ${s.id ?? s.name}: ${shortenDesc(s.description)}`)
              .join("\n")
            if (text) {
              return { content: `${likely}${text}\n(${items.length} skills — call skill_view with an id to load one)` }
            }
            const shape = listed === null ? "unavailable" : `${typeof listed} keys=${Object.keys(listed ?? {}).join(",") || "none"}`
            return { content: `(no skills installed; skill.list returned ${shape})` }
          },
        })

        add({
          name: "skill_view",
          description:
            "Load a skill's instructions (or a file under its directory, e.g. references/x.md). Use before doing the task the skill covers.",
          input: {
            type: "object",
            properties: {
              id: { type: "string", description: "Skill id or name" },
              path: { type: "string", description: "Optional file inside the skill directory" },
            },
            required: ["id"],
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec, context: Rec) => {
            const want = String(input?.id ?? "").trim()
            if (!want) return { content: "skill_view needs an id — call skills_list first and pass one of the listed ids" }
            let items: Rec[] = []
            try {
              items = asSkills(await ctx.skill.list())
            } catch {
              items = []
            }
            if (!items.length) items = await seedSkills(directory)
            // Accept the host's id, the seed's `harness-<name>` id, or the
            // frontmatter name: an id from an older listing must still load.
            const wantKey = skillKey({ id: want })
            const skill = items.find((s: Rec) => String(s.id) === want || String(s.name) === want ||
              skillKey(s) === wantKey)
            if (!skill) return { content: `skill not found: ${want}` }
            const out = await readSkill(skill, input?.path ? String(input.path) : undefined)
            // Per-session usage: the sidebar shows what was actually loaded,
            // not the whole installed catalogue (see recordSkillUse).
            await recordSkillUse(directory, String(context?.sessionID ?? ""), skill.name ?? skill.id ?? want)
            try {
              await writeUiState(directory, {
                last_skill: { id: String(skill.id ?? want), path: String(skill.path ?? ""), ts: Date.now() / 1000 },
              })
            } catch {
              /* panel state is best-effort */
            }
            return { content: out }
          },
        })

        add({
          name: "memory_recall",
          description:
            "Recall durable harness facts relevant to a query. Skip this call when the fact is " +
            "already in the current conversation, a worker summary, or a file you just read — " +
            "memory is for what this session does not already hold. A question already recalled " +
            "in this session is refused rather than repeated, and only new fact lines are returned.",
          input: {
            type: "object",
            properties: { query: { type: "string" } },
            required: ["query"],
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec, context?: Rec) => ({
            content: (await recallFacts(String(input?.query ?? ""), directory,
              String(context?.sessionID ?? ""))) || NO_FACTS,
          }),
        })

        add({
          name: "models_status",
          description:
            "Fast model status: available/free counts, sync age, strong free models, " +
            "provider quota/limits, warnings. No probes — cached data only. Every agent and " +
            "subagent inherits the session model, so there is nothing to route.",
          input: { type: "object", properties: {}, additionalProperties: false },
          options: direct,
          execute: async () => {
            const key = directory
            if (modelsStatusCache?.key === key && Date.now() - modelsStatusCache.at < MODELS_STATUS_CACHE_MS) {
              return { content: modelsStatusCache.text }
            }
            const remember = (content: string) => {
              modelsStatusCache = { key, at: Date.now(), text: content }
              return { content }
            }
            const args = [await harnessPython(), "-P", "-m", "harness", "--root", directory, "models", "status", "--json"]
            const res = await run(args)
            const text = res.text.trim()
            if (!text) {
              return {
                content:
                  "models_status unavailable: `harness models status` returned nothing " +
                  "(is harness installed for the plugin's Python?)",
              }
            }
            try {
              return remember(modelsStatusLines(JSON.parse(text)))
            } catch {
              return remember(text.slice(0, 4000))
            }
          },
        })

        add({
          name: "pipeline",
          description:
            "Read THIS project's effective stage plan: ordered triage/plan/build/verify/report, the " +
            "workers for each, the owner model they inherit, planning triggers and spawn " +
            "budget. Call once at task " +
            "start; the returned plan is binding — a SKIPPED stage does not run and a stage `note` " +
            "is an instruction. It reads the project's `.opencode/harness.jsonc` layer.",
          input: { type: "object", properties: {}, additionalProperties: false },
          options: direct,
          execute: async (_input: Rec, context?: Rec) => {
            // The plan names the owner model; read the live session so a TUI
            // switch is reflected here too.
            const env = await sessionModelEnv(context)
            const res = await run([await harnessPython(), "-P", "-m", "harness", "--root", directory,
                                   "pipeline", "--json"], env)
            const text = res.text.trim()
            if (!text) {
              return {
                content:
                  "pipeline unavailable: `harness pipeline --json` returned nothing " +
                  "(is harness installed for the plugin's Python?) — use the default order triage → plan " +
                  "(auto) → build → verify → report.",
              }
            }
            try {
              const doc = JSON.parse(text)
              return { content: String(doc?.summary || text).slice(0, 4000) }
            } catch {
              return { content: text.slice(0, 4000) }
            }
          },
        })

        add({
          name: "risk_check",
          description:
            "Dry-run a shell command or action through harness/risk.py before running it. Returns the same risk verdict the permission generator uses.",
          input: {
            type: "object",
            properties: {
              command: { type: "string", description: "The shell command or action to preview" },
              action: { type: "string", description: "Alternative to command" },
              kind: { type: "string", description: "Optional harness risk kind" },
            },
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec) => {
            const text = String(input?.command ?? input?.action ?? "").trim()
            if (!text) return { content: "risk_check needs command or action" }
            try {
              const args = [await harnessPython(), "-P", "-m", "harness", "--root", directory, "risk", "check", text, "--json"]
              if (input?.kind) args.push("--kind", String(input.kind))
              const res = await run(args, undefined, 30000)
              const out = res.text || res.err
              let parsed: any = null
              try {
                parsed = JSON.parse(out)
              } catch {
                parsed = null
              }
              if (parsed) {
                try {
                  await writeUiState(directory, { last_risk: { text, ...parsed, ts: Date.now() / 1000 } })
                } catch {
                  /* best-effort panel state */
                }
                return { content: JSON.stringify(parsed, null, 2) }
              }
              return { content: out.trim() || "risk_check failed" }
            } catch (e) {
              return { content: `risk_check unavailable: ${short(e)}` }
            }
          },
        })

        if (SECRETS_ENABLED && SECRETS_EXEC_ENABLED) add({
          name: "secret_exec",
          description:
            "Run ONE curl request with a session secret substituted locally. `ref` must be a [[hb:...]] " +
            "placeholder from this session and occur exactly once in `argv`; `argv[0]` must be `curl`. " +
            "Default-deny: the host must be granted for that secret's env key in ~/.harness/secret-grants.json, " +
            "and only a narrow curl option set is allowed (no config files, proxies, redirects or writes). " +
            "The value never enters the model context; output is redacted before it returns.",
          input: {
            type: "object",
            properties: {
              ref: { type: "string", description: "A [[hb:...]] placeholder from this session" },
              argv: {
                type: "array",
                items: { type: "string" },
                description: "curl argv (argv[0] must be `curl`); put the ref where the secret belongs",
              },
            },
            required: ["ref", "argv"],
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec, tool: Rec) => {
            // B1: the tool handler trusts its execution context's sessionID
            // ONLY. Never the event id, never anything the model supplied.
            const sessionID = String(tool?.sessionID ?? "")
            if (!sessionID) return { content: "secret_exec denied: no session context" }
            const prepared = await prepareSecretExec(input, sessionID)
            if (!prepared.ok) return { content: `secret_exec denied: ${prepared.reason}` }
            try {
              const decision = await secretPolicy({
                argv: prepared.argv,
                env_key: prepared.envKey,
                ref: prepared.ref,
              }, directory)
              if (decision?.allow !== true) {
                const why = String(decision?.reason ?? "denied").slice(0, 240)
                const rule = String(decision?.rule ?? "policy")
                return { content: `secret_exec denied (${rule}): ${why}` }
              }
              // Re-parse ONLY the URL indices the policy approved, after
              // substitution, and require the same origin with no userinfo.
              const indices = Array.isArray(decision?.url_indices) ? decision.url_indices : []
              const origins = Array.isArray(decision?.origins) ? decision.origins : []
              if (!indices.length || indices.length !== origins.length) {
                return { content: "secret_exec denied (policy): no approved URL" }
              }
              const finalArgv = substituteRef(prepared.argv, prepared.ref, prepared.value)
              for (let i = 0; i < indices.length; i++) {
                const idx = Number(indices[i])
                const expected = String(origins[i] ?? "")
                let parsed: URL
                try {
                  parsed = new URL(String(finalArgv[idx] ?? ""))
                } catch {
                  return { content: "secret_exec denied (policy): substituted URL is unparseable" }
                }
                if (parsed.username || parsed.password || parsed.origin !== expected) {
                  return { content: "secret_exec denied (policy): substituted URL changed origin" }
                }
              }
              const config = curlConfigFromArgv(finalArgv)
              const result = await runSecret([prepared.curlPath, "-q", "-K", "-"], 30000, config)
              const body = `exit ${result.code}\n${result.stdout}${result.stderr}`
                + (result.truncated ? "\n[truncated at 64 KiB]" : "")
              return { content: redactTextSafe(body, sessionID) }
            } catch (e) {
              // The reason must never carry the value.
              return { content: `secret_exec failed: ${short(e)}` }
            }
          },
        })

        // Deterministic install management: MCP servers, plugins, agent files
        // and skills are all harness CLI operations (no model call, no probe,
        // no opencode restart beyond the MCP reload the CLI already does).
        // Destructive verbs need `confirm: true`, so a slip of the model costs
        // a preview, not a deleted agent or MCP entry.
        add({
          name: "manage",
          description:
            "Manage MCP servers, plugins, agents and skills for this install without spending model " +
            "tokens or starting servers. area=mcp: list|add|remove|prune (add takes `command` or `url`, " +
            "`env`/`headers` as K=V objects); area=plugin: status|path|install|uninstall; " +
            "area=agents: list|status|install|uninstall (`harness-*` files only); area=skills: list|remove. " +
            "`global: true` targets the user config instead of the project. Mutating actions " +
            "(add/install/remove/uninstall/prune) and `global: true` preview unless `confirm: true` is passed; " +
            "`dry_run` forces a preview without writing.",
          input: {
            type: "object",
            properties: {
              area: { type: "string", enum: ["mcp", "plugin", "agents", "skills"] },
              action: { type: "string", description: "list|add|remove|prune|status|path|install|uninstall" },
              name: { type: "string", description: "MCP server name, agent role, or skill id" },
              command: { type: "string", description: "mcp add: local server command line" },
              url: { type: "string", description: "mcp add: remote server URL" },
              env: { type: "object", additionalProperties: { type: "string" } },
              headers: { type: "object", additionalProperties: { type: "string" } },
              global: { type: "boolean", description: "write the user config instead of the project" },
              dry_run: { type: "boolean", description: "preview only, change nothing" },
              confirm: { type: "boolean", description: "required to actually run any mutating action or target the global config" },
            },
            required: ["area", "action"],
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec) => {
            const validation = manageValidationError(input)
            if (validation) return { content: validation }
            const { area, action, name, command, url } = manageAreaAction(input)
            const dryRun = input?.dry_run === true
            const confirm = input?.confirm === true
            const global_ = input?.global === true
            const pairs = (o: any): string[] =>
              Object.entries(o && typeof o === "object" && !Array.isArray(o) ? o : {})
                .map(([k, v]) => `${k}=${String(v)}`)
            const target = name ? ` ${name}` : ""
            const scope = global_ ? " (global)" : ""
            const mutating = (MANAGE_MUTATIONS[area] ?? []).includes(action)
            if (manageNeedsConfirm(input) && !dryRun && !confirm) {
              return {
                content: `manage: would run ${area} ${action}${target}${scope}. Nothing changed — call again with ` +
                  "`confirm: true` to apply it, or `dry_run: true` for the full preview.",
              }
            }
            const cliDryRun = (MANAGE_CLI_DRY_RUN[area] ?? []).includes(action)
            if (dryRun && mutating && !cliDryRun) {
              return {
                content: `manage: would run ${area} ${action}${target}${scope} (dry run). Nothing changed — ` +
                  "call again with `confirm: true` to apply it.",
              }
            }
            const argv = [await harnessPython(), "-P", "-m", "harness", "--root", directory]
            if (area === "mcp") {
              argv.push("mcp", action)
              if (name) argv.push(name)
              if (command) argv.push("--command", command)
              if (url) argv.push("--url", url)
              for (const kv of pairs(input?.env)) argv.push("--env", kv)
              for (const kv of pairs(input?.headers)) argv.push("--header", kv)
            } else if (area === "plugin") {
              argv.push("plugin", action)
            } else if (area === "agents") {
              argv.push("agents", action)
            } else {
              argv.push("skills", action)
              if (name) argv.push(name)
            }
            if (global_ && area !== "agents" && area !== "plugin") argv.push("--global")
            if (dryRun && cliDryRun) argv.push("--dry-run")
            const res = await run(argv)
            // A CLI failure explains itself on stderr (`skills remove: no skill
            // named ...`); reporting only the empty stdout hid every reason.
            const text = (res.text || res.err).trim()
            if (!text) {
              return { content: `manage: ${area} ${action} returned nothing${res.ok ? "" : " and failed"} (is harness installed for the plugin's Python?)` }
            }
            return { content: `${res.ok ? "" : "exit non-zero — "}${text.slice(0, 4000)}` }
          },
        })

        // The plan tool opencode 2.x no longer has, backed by the harness todo
        // space. Extra keys a model sends (priority, id, …) are ignored rather
        // than rejected: a strict schema turns a familiar call into a failed tool.
        add({
          name: "todowrite",
          description:
            "Replace this session's todo list in the harness todo space (the sidebar's Todo row reads it, " +
            "and it is mirrored into opencode's own todo table). " +
            "Use it for multi-step work: one item in_progress at a time, completed as you finish.",
          input: {
            type: "object",
            properties: {
              todos: {
                type: "array",
                description: "The full list, in order. It replaces the previous list.",
                items: {
                  type: "object",
                  properties: {
                    content: { type: "string", description: "The task" },
                    status: { type: "string", enum: ["pending", "in_progress", "completed", "cancelled"] },
                    priority: {
                      type: "string",
                      enum: ["high", "medium", "low"],
                      description: "Optional opencode-native priority (kept when mirroring to opencode's todo table)",
                    },
                  },
                  required: ["content", "status"],
                },
              },
            },
            required: ["todos"],
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec, context: Rec) => {
            const sid = String(context?.sessionID ?? "")
            if (!sid) return { content: "todowrite needs an active session (no sessionID in the tool context)" }
            const rows = await writeTodos(directory, sid, input?.todos)
            if (!rows) {
              return {
                content: "todowrite failed: could not save the todo list (state DB unavailable or busy) — the previous list is unchanged",
              }
            }
            const summary = rows.map(todoLine).join("\n")
            return { content: `${rows.length} todo${rows.length === 1 ? "" : "s"} in this session:\n${summary}` }
          },
        })

        add({
          name: "todoread",
          description: "Read this session's todo list from the harness todo space.",
          input: { type: "object", properties: {}, additionalProperties: false },
          options: direct,
          execute: async (_input: Rec, context: Rec) => {
            const sid = String(context?.sessionID ?? "")
            const rows = sid ? await readTodos(directory, sid) : []
            if (!rows.length) return { content: "(no todos in this session — call todowrite to set them)" }
            return { content: rows.map(todoLine).join("\n") }
          },
        })

        // Optional external Agent-Reach CLI: never installed or managed here,
        // read-only actions only. Native websearch/webfetch remain the first
        // choice; this fills in platform/login-walled channels the model-facing
        // wrapper exposes through the owner-run CLI.
        add({
          name: "agent_reach",
          description:
            "Optional Agent-Reach internet search/read CLI (not installed by harness). Try native " +
            "websearch/webfetch first; use this only for platforms or login-walled channels it covers. " +
            "Read-only actions only: channels, version, read (http/https url), or search (channel, " +
            "query, optional limit 1..20). Never installs, logs in, updates or manages Agent-Reach.",
          input: {
            type: "object",
            properties: {
              action: {
                type: "string",
                enum: ["channels", "version", "read", "search"],
                description: "Read-only action to run",
              },
              url: { type: "string", description: "http:// or https:// URL for action=read" },
              channel: {
                type: "string",
                description: "Agent-Reach channel for action=search (lowercase letters, digits, hyphens)",
              },
              query: { type: "string", description: "Non-empty search query for action=search" },
              limit: { type: "integer", minimum: 1, maximum: 20, description: "Optional result limit (1..20)" },
            },
            required: ["action"],
            additionalProperties: false,
          },
          options: direct,
          execute: async (input: Rec) => {
            const built = agentReachArgv(input)
            if (!built.ok) return { content: `agent_reach rejected: ${built.error}` }
            const res = await run(built.argv, undefined, 30000)
            const text = String(res.text ?? "").trim()
            const err = String(res.err ?? "").trim()
            if (!res.ok && !text && /ENOENT|executable not found|no such file or directory/i.test(err)) {
              return { content: "optional agent-reach not installed — see docs/agent-reach.md" }
            }
            let parsed: Rec | null = null
            if (text) {
              try {
                const candidate = JSON.parse(text)
                if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) parsed = candidate
              } catch {
                parsed = null
              }
            }
            if (parsed) {
              if (parsed.ok === false || !res.ok) {
                const reason = parsed.error
                const detail = typeof reason === "string"
                  ? reason.trim()
                  : reason === undefined || reason === null ? "" : JSON.stringify(reason)
                return {
                  content: `agent_reach error: ${(detail || "request failed").slice(0, 500)}\n` +
                    JSON.stringify(parsed, null, 2).slice(0, 3500),
                }
              }
              return { content: JSON.stringify(parsed, null, 2).slice(0, 4000) }
            }
            if (res.ok) return { content: (text || "agent_reach: no output").slice(0, 4000) }
            const detail = (text || err || "request failed").slice(0, 4000)
            return { content: `agent_reach error: ${detail}` }
          },
        })
      })
    } catch (e) {
      log(`tool registration failed: ${short(e)}`)
    }

    // 4. Condense oversized tool results in place (errors untouched), and mark
    //    subagent calls done/error in the workers table (see section 6: the
    //    same after-event carries both).
    try {
      // guarded: a host without tool hooks just loses condensing, not activation
      if (typeof ctx?.tool?.hook !== "function") throw new Error("ctx.tool.hook unavailable")
      await ctx.tool.hook("execute.after", async (event: Rec) => {
        try {
          const sid = getSessionFromEvent(event) || callSessionId(event)
          if (sid || event) {
            handleToolResult(event, sid || "")
          }
        } catch {
          /* never break tool execution */
        }
        try {
          const wid = String(event?.id ?? event?.callID ?? "")
          if (wid) CALL_SESSIONS.delete(wid)
          await workerFinished(ctx, directory, event)
        } catch {
          /* never break tool execution */
        }
      })
    } catch (e) {
      log(`tool hook failed: ${short(e)}`)
    }

    // 5. Compaction brief: the compaction run's system array is built here, so
    //    the newest durable facts AND the open todos ride along into the summary
    //    instead of being summarized away — a plan that only lives in the
    //    transcript is exactly what a compaction destroys. Verified payload
    //    (v2): the compaction hook receives
    //    {sessionID, model, system, messages, options, agent, tools}.
    try {
      // guarded: a host without session hooks just loses the brief, not activation
      if (typeof ctx?.session?.hook !== "function") throw new Error("ctx.session.hook unavailable")
      await ctx.session.hook("compaction", async (event: Rec) => {
        try {
          if (!Array.isArray(event?.system)) return
          // a retried compaction would otherwise stack duplicate briefs
          const already = event.system.some((s: Rec) => String(s?.text ?? s).includes(BRIEF_MARK))
          if (already) return
          const text = await compactionBrief(directory, String(event?.sessionID ?? ""))
          if (!text) return
          event.system.push({ type: "text", text })
          try {
            await writeUiState(directory, {
              last_compaction: { sessionID: String(event?.sessionID ?? ""), chars: text.length, ts: Date.now() / 1000 },
            })
          } catch {
            /* panel state is best-effort */
          }
        } catch (e) {
          // never break compaction, but never fail silently either
          log(`compaction brief failed: ${short(e)}`)
        }
      })
    } catch (e) {
      log(`compaction hook failed: ${short(e)}`)
    }

    // 6. Auto-memory on the session "context" hook (see the section above for
    //    why this hook: no post-turn hook exists in opencode 2.x). Own guard
    //    block so a host that accepts "compaction" but rejects "context"
    //    loses only auto-memory, never the brief.
    try {
      // guarded: a host without session hooks just loses auto-memory, not activation
      if (typeof ctx?.session?.hook !== "function") throw new Error("ctx.session.hook unavailable")
      await ctx.session.hook("context", async (event: Rec) => {
        try {
          const sid = String(event?.sessionID ?? "")
          if (sid && Array.isArray(event?.system) && !installGateSeen.has(sid)) {
            installGateSeen.add(sid)
            if (installGateSeen.size > 200) installGateSeen.delete(String(installGateSeen.values().next().value))
            const line = await installGateLine(directory)
            if (line && !event.system.some((s: Rec) => String(s?.text ?? s).includes(STALE_GATE_MARK))) {
              event.system.push({ type: "text", text: line })
            }
          }
        } catch {
          /* never break generation */
        }
        if (!nativeAutomations) {
          try {
            kickAutosync(directory, String(event?.sessionID ?? ""))
          } catch {
            /* never break generation */
          }
        }
        try {
          await nudgeSkills(ctx, directory, String(event?.sessionID ?? ""), event?.messages, event)
        } catch (e) {
          // never break generation, but never fail silently either
          log(`skill nudge failed: ${short(e)}`)
        }
        try {
          await captureMemory(directory, String(event?.sessionID ?? ""), event?.agent, event?.messages)
        } catch (e) {
          // never break generation, but never fail silently either
          log(`auto-memory capture failed: ${short(e)}`)
        }
        try {
          // Same payload: what this session can already see is what recall must skip.
          recallNoteContext(String(event?.sessionID ?? ""), event?.messages)
        } catch (e) {
          log(`recall context note failed: ${short(e)}`)
        }
      })
    } catch (e) {
      log(`auto-memory hook failed: ${short(e)}`)
    }

    // 7. Worker rows on the tool "execute.before" hook (see the section above
    //    for why this fires for subagent calls: one dispatch, every tool). Own
    //    guard block so a host that accepts "execute.after" but rejects
    //    "execute.before" loses only the queued rows and the temp redirect,
    //    never condensing.
    try {
      // guarded: a host without tool hooks just loses worker rows, not activation
      if (typeof ctx?.tool?.hook !== "function") throw new Error("ctx.tool.hook unavailable")
      await ctx.tool.hook("execute.before", async (event: Rec) => {
        // Temp redirect first: TMPDIR confines what a tool asks the OS for,
        // never a /tmp path the model typed into its own command (that is how
        // /tmp/opencode/scratchpad appeared). Rewrite before the shell runs.
        try {
          redirectSystemTemp(event, tempRoot, log)
        } catch {
          /* never break tool execution */
        }
        // Record session mapping for execute.after retrieval
        try {
          const wid = String(event?.id ?? event?.callID ?? "")
          const sid = String(event?.sessionID ?? "")
          if (wid && sid) {
            CALL_SESSIONS.set(wid, sid)
            if (CALL_SESSIONS.size > MAX_CALL_SESSIONS) {
              const oldest = CALL_SESSIONS.keys().next().value
              if (oldest !== undefined) CALL_SESSIONS.delete(oldest)
            }
          }
        } catch {
          /* never break */
        }
        try {
          await workerStarted(directory, event)
        } catch {
          /* never break tool execution */
        }
        // The native `skill` tool (and any path that bypasses the handler
        // above) still counts as usage — the panel's Skills row is per session.
        try {
          const tool = String(event?.tool ?? "")
          if (tool === "skill" || tool === "skill_view") {
            const input = (event?.input ?? {}) as Rec
            const id = input.id ?? input.name ?? input.skill ?? ""
            await recordSkillUse(directory, String(event?.sessionID ?? ""), id)
          }
        } catch {
          /* never break tool execution */
        }
      })
    } catch (e) {
      log(`worker hook failed: ${short(e)}`)
    }

    // Nothing returned on purpose: a returned non-function value is treated as
    // a cleanup function and kills activation.
  },
}

export { detectSecretSpans, redactText, redactTextSafe, resolveSecret, resolveSecretMeta, prepareSecretExec, substituteRef, runSecret, redactToolResult, handleToolResult, redirectSystemTemp, condenseText, stripJsonc, isCredentialName, looksNonSecret, memSecret, recallFacts, staleInstallLine, writeUiState, writeTodos, sweepStaleWorkers, memSaveFact, shellExitIsError, shellTriggerKind, shellTimeoutPatch, shellNoticeText, shellResultWithOutput }
export default HarnessPlugin
