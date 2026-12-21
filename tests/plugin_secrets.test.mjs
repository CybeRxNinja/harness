import { describe, it } from "node:test";
import assert from "node:assert/strict";

const {
  detectSecretSpans,
  redactText,
  redactTextSafe,
  resolveSecret,
  resolveSecretMeta,
  stripJsonc,
  memSecret,
  redactToolResult,
  handleToolResult,
} = await import("../harness/plugin/harness.ts");

describe("Secret Broker v1", () => {
  it("detectSecretSpans finds tokens", () => {
    const spans = detectSecretSpans ? detectSecretSpans("sk-abc123def456") : [];
    assert.strictEqual(spans.length > 0, true, "should detect secret span");
  });

  it("redactText replaces secret with placeholder", () => {
    const result = redactText ? redactText("api_key: my-secret-key-1234", "session-1") : "";
    assert.strictEqual(typeof result, "string");
    assert.ok(result.includes("[[hb:"), "should contain placeholder");
    assert.ok(!result.includes("my-secret-key-1234"), "secret value removed");
  });

  it("redactText preserves env assignment key but replaces value only", () => {
    const text = "api_key=sk-abc123def45678901234";
    const result = redactText ? redactText(text, "session-1") : text;
    assert.strictEqual(result.includes("api_key="), true, "key preserved");
    assert.strictEqual(result.includes("sk-"), false, "secret prefix removed");
    assert.strictEqual(result.includes("[[hb:"), true, "value replaced");
  });

  it("redactText does not redact process.env references", () => {
    const text = "process.env.API_KEY";
    const result = redactText ? redactText(text, "session-1") : text;
    assert.strictEqual(result.includes("[[hb:"), false, "process.env should not be redacted");
  });

  it("redactText removes PEM whole block", () => {
    const pem = "-----BEGIN RSA PRIVATE KEY-----\nMII...\n-----END RSA PRIVATE KEY-----";
    const result = redactText ? redactText(pem, "session-1") : pem;
    assert.strictEqual(result.includes("-----BEGIN"), false, "PEM header removed");
    assert.strictEqual(result.includes("-----END"), false, "PEM footer removed");
  });

  it("redactText replaces Bearer token but keeps Bearer word", () => {
    const text = "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9abcd1234efgh5678";
    const result = redactText ? redactText(text, "session-1") : text;
    assert.strictEqual(result.includes("Bearer"), true, "Bearer word kept");
    assert.strictEqual(result.includes("eyJhbGci"), false, "token removed");
    assert.strictEqual(result.includes("[[hb:"), true, "token replaced with placeholder");
  });

  it("redactText is idempotent (same placeholder on second pass, no nesting)", () => {
    const text = "sk-testtoken12345678";
    const r1 = redactText ? redactText(text, "session-1") : "";
    const r2 = redactText ? redactText(r1, "session-1") : "";
    assert.strictEqual(r1, r2, "second redact should leave placeholder unchanged");
    assert.strictEqual((r2.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/g) || []).length, 1, "exactly one placeholder");
  });

  it("redactText multi-secret text has two placeholders and no leftover token chars", () => {
    const text = "sk-abc123def456 and ghp_abc123def456";
    const result = redactText ? redactText(text, "session-1") : text;
    const matches = result.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/g) || [];
    assert.strictEqual(matches.length, 2, "two placeholders for two secrets");
    assert.strictEqual(new Set(matches).size, 2, "distinct placeholders");
    assert.strictEqual(result.includes("sk-"), false, "no leftover sk- prefix");
    assert.strictEqual(result.includes("ghp_"), false, "no leftover ghp_ prefix");
    assert.strictEqual(result.includes("abc123def456"), false, "no leftover token chars");
  });

  it("redactText two secrets with surrounding text keeps context intact", () => {
    const text = "key1=sk-abc123def456 key2=ghp_abc123def456 end";
    const result = redactText ? redactText(text, "session-1") : text;
    assert.strictEqual(result.includes("key1="), true, "key name preserved");
    assert.strictEqual(result.includes("key2="), true, "second key name preserved");
    assert.strictEqual(result.includes(" end"), true, "trailing text preserved");
    assert.strictEqual(result.includes("sk-"), false, "first secret removed");
    assert.strictEqual(result.includes("ghp_"), false, "second secret removed");
  });

  it("resolveSecret returns original fake value for same session", () => {
    const text = "sk-testtoken12345678";
    const redacted = redactText ? redactText(text, "session-1") : text;
    const placeholder = redacted.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/)?.[0] ?? "";
    const resolved = resolveSecret ? resolveSecret(placeholder, "session-1") : null;
    assert.strictEqual(resolved, "sk-testtoken12345678", "same-session resolve returns original fake value");
  });

  it("resolveSecret returns null for cross-session", () => {
    const placeholder = "[[hb:deadbeef-1]]";
    const resolved = resolveSecret ? resolveSecret(placeholder, "other-session") : null;
    assert.strictEqual(resolved, null, "cross-session resolve returns null");
  });

  it("resolveSecret does not create vault on miss", () => {
    const resolved = resolveSecret ? resolveSecret("[[hb:nonexistent-99]]", "new-sess") : null;
    assert.strictEqual(resolved, null);
  });

  it("repeated secret gets same placeholder within session", () => {
    const text = "api_key=sk-testtoken12345678 and api_key=sk-testtoken12345678";
    const result = redactText ? redactText(text, "session-1") : text;
    const matches = result.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/g) || [];
    assert.strictEqual(matches.length, 2, "exactly two placeholder occurrences");
    assert.strictEqual(new Set(matches).size, 1, "same placeholder for same secret");
  });

  it("handleToolResult redacts error event that condense skips", () => {
    const event = { status: "error", result: { content: [{ type: "text", text: "ghp_abc123def456 error output" }] } };
    handleToolResult ? handleToolResult(event, "session-1") : null;
    const text = event.result?.content?.[0]?.text ?? "";
    assert.strictEqual(text.includes("ghp_"), false, "secret prefix removed from error");
    assert.strictEqual(text.includes("[[hb:"), true, "placeholder present in error");
  });

  it("redactToolResult redacts error status and short text (<4000)", () => {
    const event = { status: "error", result: { content: [{ type: "text", text: "sk-abc123def456 short" }] } };
    redactToolResult ? redactToolResult(event, "session-1") : null;
    const text = event.result?.content?.[0]?.text ?? "";
    assert.strictEqual(text.includes("sk-"), false, "secret prefix removed");
    assert.strictEqual(text.includes("[[hb:"), true, "placeholder present");
  });

  it("redactText skips spans overlapping existing placeholders and does not nest", () => {
    const text = "some [[hb:deadbeef-1]] value";
    const result = redactText ? redactText(text, "session-1") : text;
    assert.strictEqual(result.includes("[[hb:deadbeef-1]]"), true, "existing placeholder preserved");
    const placeholders = result.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/g) || [];
    assert.strictEqual(placeholders.length, 1, "only one placeholder, no nesting");
  });

  it("env assignment does not nest when value is already a placeholder", () => {
    const text = "SECRET=[[hb:deadbeef-1]]";
    const result = redactText ? redactText(text, "session-1") : text;
    const placeholders = result.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/g) || [];
    assert.strictEqual(placeholders.length, 1, "no nesting on placeholder value");
  });
});

describe("Secret Broker: identifier-shaped detection", () => {
  // The old substring rule saw `pat` in `compatibility_date`/`path` and `auth`
  // in `author`, so a live session read wrangler.toml as
  // compatibility_date = "[[hb:…]]" and could not see (or safely edit) it.
  const plain = [
    'compatibility_date = "2026-09-10"',
    'path = "/home/me/project/src"',
    'author = "Jane Doe"',
    'pattern = "abcdefgh"',
    'PRIVATE_KEY_PATH = "/home/me/key.pem"',
    'version = "1.2.3"',
    // `OAuth` ends in `Auth`; the protocol name is not a credential key.
    'OAuth = "client-credentials"',
  ];
  for (const text of plain) {
    it(`leaves ${text} alone`, () => {
      const out = redactText(text, "sid-plain");
      assert.equal(out.includes("[[hb:"), false, out);
    });
  }

  it("still redacts whole-token credential names", () => {
    for (const text of [
      'GITHUB_TOKEN="ghp_abc123def456"',
      "client_secret = abc123def456",
      "PGPASSWORD=hunter2xyz",
      "API_KEY=my-secret-key-1234",
    ]) {
      const out = redactText(text, "sid-real");
      assert.ok(out.includes("[[hb:"), `${text} -> ${out}`);
    }
  });
});

describe("Secret Broker: redaction hardening (B8/C1/C2/A2/A11)", () => {
  it("leaves ordinary key/camelCase code identifiers alone", () => {
    for (const text of [
      '  key = line.slice(0, i).trim()',
      'const cacheKey = loadKey()',
      'const skillKey = "abcdef"',
      'env_key = "abcdef"',
    ]) {
      const out = redactText(text, "sid-false-positive");
      assert.equal(out.includes("[[hb:"), false, `${text} -> ${out}`);
    }
  });

  it("redacts short credential values and their derived forms", () => {
    const sid = "sid-short-derived";
    const out = redactText("DB_PASSWORD=abc123", sid);
    const ref = out.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/)?.[0] ?? "";
    assert.ok(ref, out);
    assert.equal(out.includes("abc123"), false, out);
    assert.equal(resolveSecret(ref, sid), "abc123");
    const encoded = Buffer.from("abc123", "utf8").toString("base64");
    const derived = redactText(`payload=${encoded}`, sid);
    assert.ok(derived.includes(ref), derived);
    assert.equal(derived.includes(encoded), false, derived);
  });

  it("rejects code-expression RHS values", () => {
    for (const text of [
      "password = checkPassword(user)",
      "token = req.headers.authorization",
      "secret = [1, 2]",
      "secret = {a: 1}",
      "token = foo, bar",
      "secret = someValue;",
    ]) {
      const spans = detectSecretSpans(text);
      assert.equal(spans.length, 0, `${text} -> ${JSON.stringify(spans)}`);
      assert.equal(redactText(text, "sid-code").includes("[[hb:"), false, text);
    }
  });

  it("skips existing placeholders for env and scheme assignments", () => {
    for (const text of [
      "DB_PASSWORD=[[hb:deadbeef-1]]",
      'secret: "[[hb:deadbeef-1]]"',
      "postgres://user:[[hb:deadbeef-1]]@db.example/x",
    ]) {
      assert.equal(detectSecretSpans(text).length, 0, text);
      assert.equal(redactText(text, "sid-placeholder"), text);
    }
  });

  it("redactTextSafe fails closed when redaction throws", () => {
    const secret = "sk-failclosed-1234567890";
    const bomb = Object.create(null);
    Object.defineProperty(bomb, "toString", {
      value: () => { throw new Error(secret); },
    });
    const out = redactTextSafe(bomb, "sid-fail-safe");
    assert.equal(typeof out, "string");
    assert.equal(out.includes(secret), false, "raw secret must never be returned");
    assert.equal(out, "[redacted]");
  });

  it("does not create empty vaults for ordinary output", () => {
    const sid = "sid-empty-vault-keep";
    const secret = "sk-keep-vault-1234567890";
    const first = redactText(secret, sid);
    const ref = first.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/)?.[0] ?? "";
    assert.ok(ref, first);
    for (let i = 0; i < 64; i++) {
      redactText(`ordinary output line ${i}`, `sid-empty-vault-fill-${i}`);
    }
    assert.equal(resolveSecret(ref, sid), secret);
    assert.equal(redactText(ref, sid), ref);
  });

  it("refreshes LRU before eviction at capacity", () => {
    let target = null;
    for (let i = 0; i < 70; i++) {
      const sid = `sid-lru-${i}`;
      const secret = `sk-lru-${i}-abcdefghijklmnop`;
      const out = redactText(secret, sid);
      if (i === 6) {
        const ref = out.match(/\[\[hb:[a-f0-9]{8}-\d+\]\]/)?.[0] ?? "";
        assert.ok(ref, out);
        target = { sid, secret, ref };
      }
    }
    // After 70 fresh sessions the last 64 are resident and session 6 is the
    // oldest. Hitting it must refresh, not evict and recreate, its vault.
    assert.ok(target);
    const refreshed = redactText(target.secret, target.sid);
    assert.equal(refreshed, target.ref, "existing placeholder must stay stable");
    const meta = resolveSecretMeta(target.ref, target.sid);
    assert.ok(meta);
    assert.equal(meta.value, target.secret);
  });

  it("stripJsonc preserves string content and strips only real comments/trailing commas", () => {
    const src = `{
  // line comment
  "a": "a // b",
  "b": "a /* x */ c",
  "c": "v,}",
  "d": [1, 2,],
  "e": "escaped \\" // not a comment",
  /* block comment */
  "f": "back\\\\slash",
}`;
    const parsed = JSON.parse(stripJsonc(src));
    assert.equal(parsed.a, "a // b");
    assert.equal(parsed.b, "a /* x */ c");
    assert.equal(parsed.c, "v,}");
    assert.deepEqual(parsed.d, [1, 2]);
    assert.equal(parsed.e, 'escaped " // not a comment');
    assert.equal(parsed.f, 'back\\slash');
  });

  it("memSecret mirrors the Python placeholder-value exemption", () => {
    assert.equal(memSecret("secret: process.env.SESSION_SECRET"), false);
    assert.equal(memSecret("api_key: os.environ['X']"), false);
    assert.equal(memSecret("token: ${TOKEN}"), false);
    assert.equal(memSecret("password: your-password"), false);
    assert.equal(memSecret("token: [[hb:deadbeef-1]]"), false);
    assert.equal(memSecret("secret: abcdef123456"), true);
    assert.equal(memSecret("GITHUB_TOKEN=ghp_abcdefghijklmnop"), true);
  });
});
