"""The Pipeline row shows the project's EFFECTIVE stage plan.

The orchestrator is told to call `pipeline` at task start and follow the
document it returns; a sidebar that renders its own guess would put the owner
and the agent on different plans. So the TUI shells out to
`harness pipeline --json` (Python owns defaults, layering and validation) and
only formats that answer. This file runs the formatter exactly as written
(sliced out of tui.tsx, no JSX, no Bun global) under plain node, and pins the
wiring that feeds it.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRATCH = REPO_ROOT / ".opencode" / "temp"


def _tui_text():
    sys.path.insert(0, str(REPO_ROOT))
    from harness.cli import _plugin_files

    path = Path(_plugin_files()[1])
    assert REPO_ROOT in path.parents
    return path.read_text()


def _slice(text, start, end):
    a = text.find(start)
    b = text.find(end, a + 1) if a >= 0 else -1
    assert 0 <= a < b, f"anchors missing or out of order: {start!r} -> {end!r}"
    return text[a:b]


def _driver(tui):
    """`wcut` + `pipelineLines`, spliced into one node-runnable .ts."""
    wcut = _slice(tui, "function wcut(value: unknown, max: number): string {",
                  "/**\n * Split a detail line")
    plan = _slice(tui, "function pipelineLines(doc: Rec): string[] {",
                  "let pipelineCache")
    driver = r'''
const stage = (order: number, id: string, extra: any = {}) => ({
  order, id, enabled: true, workers: [], optional: [], note: "", ...extra,
})
const doc = {
  root: "/tmp/proj",
  sources: { defaults: true, user: null, project: null },
  model: "acme/reason-9",
  max_spawns: 8,
  plan_when: [
    { id: "multi_file", text: "more than one file" },
    { id: "ambiguous", text: "ambiguous" },
    { id: "interface", text: "interface" },
    { id: "security", text: "security" },
    { id: "hard_to_undo", text: "hard to undo" },
  ],
  stages: [
    stage(1, "triage"),
    stage(2, "plan", { enabled: "auto",
      workers: ["plan-consultant", "plan-reviewer"] }),
    stage(3, "build", { workers: ["general"] }),
    stage(4, "verify", { workers: ["test-engineer"], optional: ["code-reviewer"] }),
    stage(5, "report"),
  ],
}
const project = JSON.parse(JSON.stringify(doc))
project.sources = { defaults: true, user: null, project: "/tmp/proj/.opencode/harness.jsonc" }
project.stages[1] = stage(2, "plan", { enabled: false })
project.stages[2] = stage(3, "build", { workers: ["general"], note: "keep the diff small" })
project.stages[3] = stage(4, "verify", { workers: ["test-engineer"], optional: [] })
project.plan_when = [{ id: "security", text: "security" }]

const always = JSON.parse(JSON.stringify(doc))
always.stages[1] = stage(2, "plan", { enabled: true,
  workers: ["plan-consultant", "plan-reviewer"] })
always.plan_when = []
const never = JSON.parse(JSON.stringify(always))
never.stages[1].enabled = "auto"

const autoModel = JSON.parse(JSON.stringify(doc))
autoModel.model = ""
const swapped = JSON.parse(JSON.stringify(doc))
swapped.model = "other/fast-1"

console.log(JSON.stringify({
  defaults: pipelineLines(doc),
  project: pipelineLines(project),
  always: pipelineLines(always),
  never: pipelineLines(never),
  autoModel: pipelineLines(autoModel),
  swapped: pipelineLines(swapped),
  empty: pipelineLines({}),
}))
'''
    path = SCRATCH / "pipeline_row.ts"
    SCRATCH.mkdir(parents=True, exist_ok=True)
    path.write_text(wcut + "\n" + plan + "\n" + driver)
    return path


NODE = shutil.which("node")


def _run():
    if not NODE:
        return None
    script = _driver(_tui_text())
    r = subprocess.run([NODE, str(script)], capture_output=True, text=True,
                       timeout=60, cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout)


def test_default_plan_lists_stages_workers_triggers_and_budget():
    out = _run()
    if out is None:
        print("node not found - Pipeline formatter case skipped")
        return
    lines = out["defaults"]
    assert lines[0] == "source defaults · spawns 8", lines
    assert "1 triage · no spawn" in lines, lines
    # the plan roles lose their stage prefix so both fit one row line
    assert "2 plan · consultant+reviewer" in lines, lines
    assert "3 build · general" in lines, lines
    assert "4 verify · test-engineer (+code-reviewer)" in lines, lines
    assert "5 report · no spawn" in lines, lines
    assert "plan auto" in lines, lines
    assert "model acme/reason-9" in lines, lines
    # five default triggers, but the narrow row names two and counts the rest
    assert "when multi_file, ambiguous (+3)" in lines, lines


def test_project_override_shows_skipped_stage_note_and_narrow_triggers():
    out = _run()
    if out is None:
        print("node not found - Pipeline formatter case skipped")
        return
    lines = out["project"]
    assert lines[0] == "source project · spawns 8", lines
    assert "2 plan · skipped" in lines, lines
    assert "plan off" in lines, lines
    assert not any(l.startswith("when ") for l in lines), lines
    assert "note build: keep the diff small" in lines, lines
    # an empty optional list must not print a dangling marker
    assert "4 verify · test-engineer" in lines, lines


def test_the_model_line_tracks_models_model():
    """`models.model` is part of the plan: changing only it moves the row.

    The cache is keyed by the config file's mtime+size, so a change to any key
    in those layers — including `models.model` — re-reads the document. This
    pins the other half: the formatted row actually SHOWS that value, so the
    refresh is visible instead of a hidden re-read.
    """
    out = _run()
    if out is None:
        print("node not found - Pipeline formatter case skipped")
        return
    assert "model unresolved" in out["autoModel"], out["autoModel"]
    assert "model other/fast-1" in out["swapped"], out["swapped"]
    assert out["defaults"] != out["swapped"], "a model change must move the row"
    diff = [a for a, b in zip(out["defaults"], out["swapped"]) if a != b]
    assert diff == ["model acme/reason-9"], diff


def test_plan_policy_reads_always_and_never_automatic():
    out = _run()
    if out is None:
        print("node not found - Pipeline formatter case skipped")
        return
    assert "plan always" in out["always"], out["always"]
    assert not any(l.startswith("when ") for l in out["always"]), out["always"]
    assert "plan never automatic" in out["never"], out["never"]
    assert not any(l.startswith("when ") for l in out["never"]), out["never"]
    # no stages at all is "no plan", never an invented default list
    assert out["empty"] == []


def test_the_row_is_wired_to_the_cli_document_and_cached_by_config_mtime():
    """The panel must not render a guess: the same CLI document feeds it."""
    tui = _tui_text()
    row = tui[tui.index('id="pipeline"'):]
    row = row[:row.index("/>")]
    assert 'label="Pipeline"' in row
    assert "accent={ACCENT.pipeline}" in row
    assert "data.pipeline" in row and "data.pipelineValue" in row
    assert "pipeline: \"#" in tui  # a literal hex accent, like every other row
    # one read per config state, not per poll: the stamp key covers the
    # project file, ancestor overrides and the user layer
    assert "\"pipeline\", \"--json\"" in tui
    assert "pipelineCache" in tui and "pipelineStamp(directory" in tui
    assert "st.mtimeMs" in tui
    # the plan's model can come from opencode's own config, so that file is
    # part of the stamp too: editing it must refresh the row, not leave a stale
    # model on screen until the next config edit
    assert "opencode/opencode.json" in tui
    assert "`${directory}/opencode.json`" in tui
    # and the answer is what load() stores for the row
    assert "const plan = await pipelinePlan(directory)" in tui
    assert "data.pipeline = plan.lines" in tui


def test_pipeline_spawn_is_trusted_bounded_and_failures_retry():
    """C7: the plan child runs from `/` with `-P`, is killed on the scan
    time-box, and a transient failure is cached only for a short retry TTL."""
    tui = _tui_text()
    start = tui.index("async function pipelinePlan(directory: string)")
    body = tui[start:tui.index("\nconst HarnessTui", start)]
    assert "harnessPythonCandidates(fs)" in tui, "venv-installed harness must be reachable from the sidebar"
    assert '[py, "-P", "-m", "harness", "--root", directory, "pipeline", "--json"]' in body
    assert '"python3", "-P"' not in tui
    assert 'cwd: "/"' in body
    assert "proc?.kill?.()" in body
    assert "SCAN_MS" in body
    assert "PIPELINE_RETRY_MS" in tui
    assert "until: stages.length ? 0 : Date.now() + PIPELINE_RETRY_MS" in body
    assert "(pipelineCache.until === 0 || Date.now() < pipelineCache.until)" in body
    assert "pipelineCache = { key, ...out, until:" in body
    # no naive cache write that pins a failed lookup forever
    assert "pipelineCache = { key, ...out }" not in body
