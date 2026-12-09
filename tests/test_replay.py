from __future__ import annotations

from harness.replay import analyze_text, render


def _fence() -> str:
    return "`" * 3


def _log(parts: str) -> str:
    return f"# demo\n\n## User\n\nfix it\n\n---\n\n## Assistant\n\n{parts}"


def test_flags_repeats_zero_condense_and_nonsecret_redaction():
    fence = _fence()
    log = _log(
        f"""**Tool: shell**

**Input:**
{fence}json
{{"command": "ls   -la"}}
{fence}

out
[harness: condensed 0% (6357 → 6352 chars). Head and tail kept; re-run a narrower command for the middle.]
compatibility_date = "[[hb:57f07129-2]]"
token=[[hb:57f07129-1]]

**Tool: shell**

**Input:**
{fence}json
{{"command": "ls -la"}}
{fence}

out

## User

again

---

**Tool: read**

**Input:**
{fence}json
{{"path": "a.py"}}
{fence}

body
"""
    )
    report = analyze_text(log, "demo.md")
    assert report["turns"] == 2
    assert report["calls"] == 3
    assert report["calls_per_turn"] == 1.5
    assert any(row["count"] == 2 and row["command"] == "shell: ls -la"
               for row in report["repeated"]), report["repeated"]
    assert report["zero_condensed"] == 1
    assert [row["name"] for row in report["nonsecret_redactions"]] == ["compatibility_date"]
    assert report["redactions"] == 2
    text = render([report])
    assert "demo.md: 2 turns · 3 calls" in text
    assert "saved 0%" in text and "compatibility_date" in text


def test_clean_log_has_no_flags():
    fence = _fence()
    log = _log(
        f"""**Tool: shell**

**Input:**
{fence}json
{{"command": "pytest -q"}}
{fence}

[harness: condensed 42% (9000 → 5200 chars). Head and tail kept.]
GITHUB_TOKEN=[[hb:57f07129-1]]
"""
    )
    report = analyze_text(log, "clean.md")
    assert report["flags"] == []
    assert report["nonsecret_redactions"] == []
    assert "no session .md files found" in render([])
