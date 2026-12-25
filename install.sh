#!/usr/bin/env bash
set -euo pipefail
# Installer: harness CLI in a private venv + opencode server plugin. Stock
# opencode only — no forked TUI binary and no AppImage. Set
# HARNESS_INSTALL_REF to a tag/commit to pin the installed revision.
REPO="${HARNESS_REPO:-CybeRxNinja/harness}"
REF="${HARNESS_INSTALL_REF:-}"
SPEC="git+https://github.com/${REPO}.git"
if [ -n "$REF" ]; then
  SPEC="${SPEC}@${REF}"
fi
VENV="${HARNESS_VENV:-$HOME/.harness/venv}"
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade "$SPEC"
mkdir -p "$HOME/.local/bin"
ln -sf "$VENV/bin/harness" "$HOME/.local/bin/harness"

# Seed global skills, verify the model, and install the server plugin.
"$VENV/bin/python" -m harness setup
"$VENV/bin/python" -m harness plugin install

echo "Installed harness into $VENV. Set your model in opencode.json,"
echo "then launch stock opencode. If needed, add $HOME/.local/bin to PATH."
