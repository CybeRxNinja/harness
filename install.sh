#!/usr/bin/env bash
# Harness installer / uninstaller — one script, easy to share.
#
# Install (default: clone or update the latest repo, then install from it):
#   curl -fsSL https://raw.githubusercontent.com/CybeRxNinja/harness/main/install.sh | bash
# Install from a local checkout instead of git:
#   bash install.sh --local [DIR]
# Remove everything this installer added:
#   bash install.sh --uninstall
#
# Options:
#   --ref REF     pin a branch, tag or commit (or set HARNESS_INSTALL_REF)
#   -h, --help    show this help
#
# The installer never edits opencode.json, models, existing skills, plugins or
# agents. It only adds harness files and records them in
# ~/.harness/install-manifest.tsv, so --uninstall removes exactly those files.
set -euo pipefail

REPO="${HARNESS_REPO:-CybeRxNinja/harness}"
REPO_URL="${HARNESS_REPO_URL:-https://github.com/${REPO}.git}"
REF="${HARNESS_INSTALL_REF:-}"
HARNESS_HOME="${HARNESS_HOME:-$HOME/.harness}"
SRC="${HARNESS_SRC:-$HARNESS_HOME/src}"
VENV="${HARNESS_VENV:-$HARNESS_HOME/venv}"
BIN_DIR="$HOME/.local/bin"
BIN="$BIN_DIR/harness"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
PLUGIN_DIR="$CONFIG_DIR/plugins/harness"
LEGACY_PLUGIN="$CONFIG_DIR/plugins/harness.ts"
AGENTS_DIR="$CONFIG_DIR/agents"
MANIFEST="$HARNESS_HOME/install-manifest.tsv"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"

WORK_TMP=""
NEW_MANIFEST=""
cleanup() {
  [ -n "${NEW_MANIFEST:-}" ] && rm -f -- "$NEW_MANIFEST" 2>/dev/null || true
  [ -n "${WORK_TMP:-}" ] && rm -rf -- "$WORK_TMP" 2>/dev/null || true
}
trap cleanup EXIT

log() { printf 'install.sh: %s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: install.sh [--local [DIR] | --uninstall] [--ref REF]

  (no option)      clone or update the harness repo into ~/.harness/src
                   (fetches the latest files when the remote is newer), then
                   install the CLI, seed skills and the opencode plugin
  --local [DIR]    install from a local checkout instead of git
                   (DIR defaults to the script folder, else $PWD)
  --uninstall      remove everything this installer added (plugin, harness-*
                   agent files, CLI symlink, virtualenv, managed clone, seed
                   skills) and leave your own configs and files alone
  --ref REF        pin a branch, tag or commit (or set HARNESS_INSTALL_REF)
  -h, --help       show this help
EOF
}

MODE=install
LOCAL=0
LOCAL_DIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) MODE=uninstall ;;
    --local)
      LOCAL=1
      if [ $# -gt 1 ] && [ "${2#-}" = "$2" ]; then
        LOCAL_DIR="$2"
        shift
      fi
      ;;
    --local=*) LOCAL=1; LOCAL_DIR="${1#*=}" ;;
    --ref)
      [ $# -gt 1 ] || die "--ref needs a value"
      REF="$2"
      shift
      ;;
    --ref=*) REF="${1#*=}" ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
  shift
done
if [ "$MODE" = uninstall ] && [ "$LOCAL" = 1 ]; then
  die "--uninstall and --local cannot be used together"
fi

manifest_record() {
  local kind="$1"
  shift
  local line="$kind"
  local field
  for field in "$@"; do
    line="$line"$'\t'"$field"
  done
  printf '%s\n' "$line" >> "$NEW_MANIFEST"
}

file_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    cksum "$1" | awk '{print $1 "-" $2}'
  fi
}

# Only paths under harness-owned locations may be removed from a manifest.
safe_path() {
  local p="$1"
  case "$p" in
    ""|"/"|"$HOME"|"$HARNESS_HOME"|"$CONFIG_DIR"|"$BIN_DIR") return 1 ;;
    *"/../"*|*"/..") return 1 ;;
  esac
  case "$p" in
    "$HARNESS_HOME"/*|"$CONFIG_DIR"/*|"$BIN_DIR"/*) return 0 ;;
    *) return 1 ;;
  esac
}

snapshot_files() {
  {
    find "$HARNESS_HOME" \
      \( -path "$VENV" -o -path "$SRC" \) -prune \
      -o -type f -print 2>/dev/null || true
  } | LC_ALL=C sort > "$1"
}

snapshot_dirs() {
  {
    find "$HARNESS_HOME" \
      \( -path "$VENV" -o -path "$SRC" \) -prune \
      -o -type d -print 2>/dev/null || true
  } | LC_ALL=C sort > "$1"
}

snapshot_cfg_dirs() {
  {
    [ -d "$CONFIG_DIR" ] && find "$CONFIG_DIR" -type d 2>/dev/null
  } | LC_ALL=C sort > "$1" || true
}

RESOLVED_LOCAL=""
resolve_local() {
  local dir="${LOCAL_DIR:-}"
  if [ -z "$dir" ]; then
    if [ -f "$SELF_DIR/pyproject.toml" ] && [ -d "$SELF_DIR/harness" ]; then
      dir="$SELF_DIR"
    else
      dir="$PWD"
    fi
  fi
  cd "$dir" 2>/dev/null || die "not a directory: $dir"
  dir="$(pwd)"
  if [ ! -f "$dir/pyproject.toml" ] || [ ! -d "$dir/harness" ]; then
    die "not a harness checkout: $dir (need pyproject.toml and harness/)"
  fi
  RESOLVED_LOCAL="$dir"
}

CLONE_CREATED=0
fetch_source() {
  command -v git >/dev/null 2>&1 \
    || die "git is required for the default install (or pass --local DIR)"
  local ref="${REF:-HEAD}"
  if [ -e "$SRC/.git" ]; then
    [ -z "$(git -C "$SRC" status --porcelain --untracked-files=no 2>/dev/null)" ] \
      || die "$SRC has uncommitted changes; use --local \"$SRC\" to install it, or clean it"
    git -C "$SRC" fetch --quiet origin "$ref" \
      || die "cannot fetch $ref from $REPO_URL"
    local target current
    target="$(git -C "$SRC" rev-parse --verify 'FETCH_HEAD^{commit}')"
    current="$(git -C "$SRC" rev-parse HEAD)"
    if [ "$target" = "$current" ]; then
      log "repo is up to date ($SRC at $(git -C "$SRC" rev-parse --short HEAD))"
    elif [ -n "$REF" ]; then
      git -C "$SRC" checkout --quiet --detach "$target"
      log "checked out $REF ($(git -C "$SRC" rev-parse --short HEAD))"
    elif git -C "$SRC" merge-base --is-ancestor "$current" "$target" 2>/dev/null; then
      git -C "$SRC" merge --ff-only --quiet "$target"
      log "updated $SRC to latest ($(git -C "$SRC" rev-parse --short "$current") -> $(git -C "$SRC" rev-parse --short HEAD))"
    else
      die "$SRC has commits that are not on the remote; use --local \"$SRC\" to install it, or remove $SRC and re-run"
    fi
  elif [ -e "$SRC" ]; then
    if [ -d "$SRC" ] && [ -z "$(ls -A "$SRC" 2>/dev/null)" ]; then
      rmdir "$SRC" 2>/dev/null || true
    else
      die "$SRC exists but is not a git clone; move it away or pass --local DIR"
    fi
  fi
  if [ ! -e "$SRC/.git" ]; then
    mkdir -p "$(dirname "$SRC")"
    git clone --quiet "$REPO_URL" "$SRC" \
      || die "cannot clone $REPO_URL into $SRC"
    if [ -n "$REF" ]; then
      git -C "$SRC" checkout --quiet "$REF" \
        || die "cannot check out $REF"
    fi
    CLONE_CREATED=1
    log "cloned $REPO_URL to $SRC ($(git -C "$SRC" rev-parse --short HEAD))"
  fi
}

install_all() {
  local src="" git_mode=0
  if [ "$LOCAL" = 1 ]; then
    resolve_local
    src="$RESOLVED_LOCAL"
  else
    fetch_source
    src="$SRC"
    git_mode=1
  fi
  [ -f "$src/pyproject.toml" ] && [ -d "$src/harness" ] \
    || die "not a harness checkout: $src"
  command -v python3 >/dev/null 2>&1 || die "python3 is required (>= 3.11)"
  python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Python >= 3.11 is required"

  mkdir -p "$HARNESS_HOME"
  WORK_TMP="$(mktemp -d "${TMPDIR:-/tmp}/harness-install.XXXXXX")"
  NEW_MANIFEST="$WORK_TMP/manifest.new"
  : > "$NEW_MANIFEST"

  snapshot_files "$WORK_TMP/files.before"
  snapshot_dirs "$WORK_TMP/dirs.before"

  # Never overwrite a pre-existing harness binary that is not our symlink:
  # keep it as a backup and restore it on --uninstall.
  if [ -e "$BIN" ] || [ -L "$BIN" ]; then
    if [ -L "$BIN" ] && [ "$(readlink "$BIN")" = "$VENV/bin/harness" ]; then
      :
    else
      local stamp backup n=1
      stamp="$(date +%Y%m%d%H%M%S)"
      backup="${BIN}.bak.${stamp}"
      while [ -e "$backup" ] || [ -L "$backup" ]; do
        backup="${BIN}.bak.${stamp}.${n}"
        n=$((n + 1))
      done
      mv -- "$BIN" "$backup"
      manifest_record backup "$backup" "$BIN"
      log "saved existing $BIN to $backup"
    fi
  fi
  if [ ! -d "$HOME/.local" ]; then
    manifest_record dir "$HOME/.local"
  fi
  if [ ! -d "$BIN_DIR" ]; then
    manifest_record dir "$BIN_DIR"
  fi
  mkdir -p "$BIN_DIR"

  if [ ! -e "$VENV" ]; then
    mkdir -p "$(dirname "$VENV")"
    python3 -m venv "$VENV" || die "cannot create virtualenv at $VENV"
    manifest_record tree "$VENV"
  elif [ -x "$VENV/bin/python" ]; then
    # The default ~/.harness/venv is harness-owned (older installs used it).
    if [ "$VENV" = "$HARNESS_HOME/venv" ]; then
      manifest_record tree "$VENV"
    fi
  else
    die "$VENV exists but is not a virtualenv; move it away and re-run"
  fi

  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check \
    --force-reinstall --no-deps "$src" \
    || die "pip install from $src failed"
  ln -sfn "$VENV/bin/harness" "$BIN"
  manifest_record owned "$BIN"

  # Seed missing skills and check the model backend. Existing skills are
  # never overwritten (ensure_seed_skills is missing-only).
  ( cd "$HARNESS_HOME" && "$VENV/bin/python" -m harness setup )

  snapshot_files "$WORK_TMP/files.after"
  snapshot_dirs "$WORK_TMP/dirs.after"
  LC_ALL=C comm -13 "$WORK_TMP/files.before" "$WORK_TMP/files.after" \
    > "$WORK_TMP/new.files" || true
  LC_ALL=C comm -13 "$WORK_TMP/dirs.before" "$WORK_TMP/dirs.after" \
    > "$WORK_TMP/new.dirs" || true
  local f d
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    case "$f" in
      "$HARNESS_HOME/skills"/*)
        manifest_record guarded "$(file_sha256 "$f")" "$f"
        ;;
      "$MANIFEST"|"$MANIFEST".*) : ;;
      *) manifest_record owned "$f" ;;
    esac
  done < "$WORK_TMP/new.files"
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    manifest_record dir "$d"
  done < "$WORK_TMP/new.dirs"

  snapshot_cfg_dirs "$WORK_TMP/cfg.before"
  ( cd "$HARNESS_HOME" && "$VENV/bin/python" -m harness plugin install )
  snapshot_cfg_dirs "$WORK_TMP/cfg.after"
  LC_ALL=C comm -13 "$WORK_TMP/cfg.before" "$WORK_TMP/cfg.after" \
    > "$WORK_TMP/new.cfg.dirs" || true
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    manifest_record dir "$d"
  done < "$WORK_TMP/new.cfg.dirs"

  # The managed clone is removed on uninstall. A folder the owner already
  # had (custom HARNESS_SRC or --local) is never recorded as owned.
  if [ "$git_mode" = 1 ] \
    && { [ "$CLONE_CREATED" = 1 ] || [ "$SRC" = "$HARNESS_HOME/src" ]; }; then
    manifest_record tree "$SRC"
  fi

  if [ -f "$MANIFEST" ]; then
    cat "$MANIFEST" >> "$WORK_TMP/merged"
  fi
  cat "$NEW_MANIFEST" >> "$WORK_TMP/merged"
  LC_ALL=C sort -u "$WORK_TMP/merged" > "$MANIFEST.tmp"
  mv -f "$MANIFEST.tmp" "$MANIFEST"

  log "installed harness into $VENV (source: $src)"
  log "plugin: $PLUGIN_DIR"
  log "agents: $AGENTS_DIR/harness-*.md"
  log "set your model in opencode.json, then launch stock opencode"
  log "undo with: install.sh --uninstall"
}

clean_seed_skills() {
  [ -x "$VENV/bin/python" ] || return 0
  "$VENV/bin/python" - "$HARNESS_HOME" <<'PY' || true
import sys
from pathlib import Path
try:
    from harness.skills import seed_source
except Exception:
    sys.exit(0)
home = Path(sys.argv[1])
dest = home / "skills"
src = seed_source()
if not src or not dest.exists():
    sys.exit(0)
files = {}
for md in src.rglob("SKILL.md"):
    sdir = dest / md.parent.parent.name / md.parent.name
    files[sdir / "SKILL.md"] = md
    for f in md.parent.rglob("*"):
        if f.is_file() and f.name != "SKILL.md":
            files[sdir / f.relative_to(md.parent)] = f
for target, seed in sorted(files.items()):
    try:
        if not target.is_file():
            continue
        if target.read_bytes() == seed.read_bytes():
            target.unlink()
            print(f"install.sh: removed {target}")
            parent = target.parent
            while parent != dest and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
        else:
            print(f"install.sh: kept modified skill file {target}")
    except OSError as e:
        print(f"install.sh: kept {target} ({e})")
if dest.is_dir() and not any(dest.iterdir()):
    try:
        dest.rmdir()
    except OSError:
        pass
PY
}

manifest_has_tree() {
  [ -f "$MANIFEST" ] || return 1
  awk -F '\t' -v p="$1" '$1 == "tree" && $2 == p { found = 1 } END { exit !found }' "$MANIFEST"
}

uninstall_all() {
  local did=0 kind a b path hash
  local repo_matches=0

  if [ -f "$MANIFEST" ]; then
    # Seed skill files and other guarded files: remove only when unchanged.
    while IFS=$'\t' read -r kind hash path; do
      [ -n "${path:-}" ] || continue
      safe_path "$path" || continue
      if [ ! -e "$path" ] && [ ! -L "$path" ]; then
        continue
      fi
      if [ -f "$path" ] && [ "$(file_sha256 "$path")" = "$hash" ]; then
        rm -f -- "$path" && log "removed $path"
        did=1
      else
        log "kept modified file $path"
      fi
    done < <(awk -F '\t' '$1 == "guarded"' "$MANIFEST")

    # Files the installer created (symlink, model cache files, ...).
    while IFS=$'\t' read -r kind path; do
      [ -n "${path:-}" ] || continue
      safe_path "$path" || continue
      if [ -d "$path" ] && [ ! -L "$path" ]; then
        continue
      fi
      if [ -e "$path" ] || [ -L "$path" ]; then
        rm -f -- "$path" && log "removed $path"
        did=1
      fi
    done < <(awk -F '\t' '$1 == "owned"' "$MANIFEST")
  fi

  # Seed skills from an install made before the manifest existed: remove only
  # files whose bytes still equal the bundled seed.
  clean_seed_skills

  # Plugin dir, legacy single-file plugin and harness-* agent files are
  # harness-owned surfaces (the same things `harness plugin uninstall` removes).
  if [ -d "$PLUGIN_DIR" ]; then
    rm -rf -- "$PLUGIN_DIR"
    log "removed plugin dir $PLUGIN_DIR"
    did=1
  fi
  if [ -e "$LEGACY_PLUGIN" ] || [ -L "$LEGACY_PLUGIN" ]; then
    rm -f -- "$LEGACY_PLUGIN"
    log "removed legacy plugin file $LEGACY_PLUGIN"
    did=1
  fi
  if [ -d "$AGENTS_DIR" ]; then
    local f
    for f in "$AGENTS_DIR"/harness-*.md; do
      [ -f "$f" ] || continue
      rm -f -- "$f" && log "removed managed agent file $f"
      did=1
    done
  fi

  # Trees created by the installer (virtualenv, managed clone).
  if [ -f "$MANIFEST" ]; then
    while IFS=$'\t' read -r kind path; do
      [ -n "${path:-}" ] || continue
      safe_path "$path" || continue
      if [ -d "$path" ]; then
        rm -rf -- "$path" && log "removed $path"
        did=1
      fi
    done < <(awk -F '\t' '$1 == "tree"' "$MANIFEST")
  fi

  # Older install.sh (no manifest) owned ~/.harness/venv, but no clone.
  if [ ! -f "$MANIFEST" ] && [ -d "$VENV" ] && [ -x "$VENV/bin/harness" ]; then
    rm -rf -- "$VENV"
    log "removed $VENV"
    did=1
  fi
  # A virtualenv that existed before the install stays; just drop our package.
  if [ -d "$VENV" ] && [ -x "$VENV/bin/python" ] \
    && "$VENV/bin/python" -m pip show harness >/dev/null 2>&1; then
    "$VENV/bin/python" -m pip uninstall -y harness >/dev/null 2>&1 || true
    log "removed harness package from $VENV (kept venv: it existed before install)"
    did=1
  fi

  # Managed clone fallback when no manifest exists.
  if [ ! -f "$MANIFEST" ] && [ -e "$SRC/.git" ] && [ "$SRC" = "$HARNESS_HOME/src" ]; then
    local remote
    remote="$(git -C "$SRC" remote get-url origin 2>/dev/null || true)"
    if [ -n "$remote" ] && { [ "$remote" = "$REPO_URL" ] \
      || [ "$remote" = "https://github.com/${REPO}.git" ] \
      || [ "$remote" = "https://github.com/${REPO}" ]; }; then
      repo_matches=1
      rm -rf -- "$SRC"
      log "removed $SRC"
      did=1
    fi
  fi

  # Restore anything the installer moved aside (e.g. a pre-existing harness
  # binary) before removing the now-empty directories.
  if [ -f "$MANIFEST" ]; then
    while IFS=$'\t' read -r kind a b; do
      [ "$kind" = backup ] || continue
      [ -n "${a:-}" ] && [ -n "${b:-}" ] || continue
      safe_path "$a" || continue
      safe_path "$b" || continue
      if [ -e "$a" ] || [ -L "$a" ]; then
        if [ ! -e "$b" ] && [ ! -L "$b" ]; then
          mv -- "$a" "$b" && log "restored $b"
        else
          log "kept backup $a (path $b is occupied)"
        fi
      fi
    done < <(awk -F '\t' '$1 == "backup"' "$MANIFEST")

    # Directories the installer created: remove only when empty.
    while IFS=$'\t' read -r kind path; do
      [ -n "${path:-}" ] || continue
      safe_path "$path" || continue
      if [ -d "$path" ]; then
        rmdir -- "$path" 2>/dev/null && did=1 || true
      fi
    done < <(awk -F '\t' '$1 == "dir"' "$MANIFEST" | LC_ALL=C sort -r)

    rm -f -- "$MANIFEST" && log "removed $MANIFEST"
  fi
  rmdir -- "$HARNESS_HOME" 2>/dev/null || true

  if [ "$did" = 0 ]; then
    log "nothing harness-owned found"
  else
    log "uninstalled; restart opencode/TUI to unload the plugin"
  fi
}

if [ "$MODE" = uninstall ]; then
  uninstall_all
else
  install_all
fi
