"""Session-replay analyzer for exported opencode session logs.

The logs are the corpus: a report flags the waste patterns the harness can
actually fix — calls per turn, identical commands run again, condensations that
saved nothing, and redactions of values that were never secrets.
"""
from __future__ import annotations

import collections
import json
import re
from pathlib import Path

TOOL_RE = re.compile(r"^\*\*Tool:\s*([^*\n]+?)\s*\*\*\s*$", re.M)
INPUT_RE = re.compile(r"\*\*Input:\*\*\s*\n```json\s*\n(.*?)\n```", re.S)
CONDENSED_RE = re.compile(r"\[harness: condensed (\d+)%")
PLACEHOLDER_RE = re.compile(r"\[\[hb:[a-f0-9]{8}-\d+\]\]")
REDACTED_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*[\"']?\[\[hb:")
USER_TURN_RE = re.compile(r"^## User\s*$", re.M)

# The same whole-token rule the plugin uses: a credential word at the end of an
# identifier, never a substring (`compatibility_date` is not a credential).
CRED_END_RE = re.compile(
    r"(?:key|keys|token|tokens|secret|secrets|password|passwd|credential|credentials|private|auth|pat)$",
    re.I,
)
NONSECRET_RE = re.compile(r"(?:^|[_-])(date|path|dir|file|url|uri|name|id|type|author)$", re.I)

CALLS_PER_TURN_LIMIT = 12


def _tool_payloads(text: str) -> list[tuple[str, dict]]:
    matches = list(TOOL_RE.finditer(text))
    out: list[tuple[str, dict]] = []
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block = text[match.end():end]
        payload: dict = {}
        found = INPUT_RE.search(block)
        if found:
            try:
                parsed = json.loads(found.group(1))
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                pass
        out.append((match.group(1).strip(), payload))
    return out


def _signature(tool: str, payload: dict) -> str:
    """One stable identity for a call: the normalized shell command when there
    is one, otherwise the canonical input JSON."""
    if tool == "shell":
        cmd = payload.get("command")
        if isinstance(cmd, str) and cmd.strip():
            return "shell: " + " ".join(cmd.split())
    try:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        raw = "<?>"
    return f"{tool}: {raw}"


def _is_nonsecret_name(name: str) -> bool:
    n = str(name or "").strip()
    if not n or CRED_END_RE.search(n):
        return False
    return bool(NONSECRET_RE.search(n))


def analyze_text(text: str, name: str = "session") -> dict:
    calls = _tool_payloads(text)
    turns = len(USER_TURN_RE.findall(text))
    per_turn = round(len(calls) / turns, 1) if turns else float(len(calls))

    counts = collections.Counter(_signature(tool, payload) for tool, payload in calls)
    repeated = [{"command": sig[:160], "count": n} for sig, n in counts.most_common() if n > 1]

    condensed = [int(m.group(1)) for m in CONDENSED_RE.finditer(text)]
    zero = sum(1 for pct in condensed if pct == 0)

    names = collections.Counter(m.group(1) for m in REDACTED_NAME_RE.finditer(text))
    nonsecret = [
        {"name": n, "count": c} for n, c in names.most_common() if _is_nonsecret_name(n)
    ]

    flags = []
    if per_turn > CALLS_PER_TURN_LIMIT:
        flags.append(f"{per_turn} calls/turn (limit {CALLS_PER_TURN_LIMIT})")
    if repeated:
        extra = sum(row["count"] - 1 for row in repeated)
        flags.append(f"{extra} repeated identical command(s): "
                     + "; ".join(row["command"] for row in repeated[:3]))
    if zero:
        flags.append(f"{zero} condensation(s) saved 0%")
    if nonsecret:
        flags.append(f"{sum(row['count'] for row in nonsecret)} non-secret redaction(s): "
                     + ", ".join(row["name"] for row in nonsecret[:4]))

    return {
        "file": name,
        "turns": turns,
        "calls": len(calls),
        "calls_per_turn": per_turn,
        "repeated": repeated[:8],
        "condensed": len(condensed),
        "zero_condensed": zero,
        "redactions": len(PLACEHOLDER_RE.findall(text)),
        "nonsecret_redactions": nonsecret[:8],
        "flags": flags,
    }


def analyze_paths(paths: list[str] | None = None) -> list[dict]:
    roots = [Path(p) for p in (paths or ["live-sessions"])]
    files: list[Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(root.glob("*.md")))
        elif root.exists():
            files.append(root)
    reports = []
    for path in files:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        reports.append(analyze_text(text, path.name))
    return reports


def render(reports: list[dict]) -> str:
    if not reports:
        return "replay: no session .md files found (pass paths or run from a project with live-sessions/)"
    lines = []
    for report in reports:
        lines.append(
            f"{report['file']}: {report['turns']} turns · {report['calls']} calls · "
            f"{report['calls_per_turn']}/turn"
        )
        lines.extend(f"  ! {flag}" for flag in report["flags"])
    turns = sum(r["turns"] for r in reports)
    calls = sum(r["calls"] for r in reports)
    rate = round(calls / turns, 1) if turns else float(calls)
    flagged = sum(len(r["flags"]) for r in reports)
    lines.append(
        f"corpus: {len(reports)} file(s) · {turns} turns · {calls} calls · "
        f"{rate}/turn · {flagged} flag(s)"
    )
    return "\n".join(lines)
