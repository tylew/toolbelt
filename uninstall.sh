#!/usr/bin/env bash
# Uninstall: reverse of install.sh. Removes the guarded toolbelt block from your
# dotfiles (~/.zshrc, ~/.zshenv) and the skill symlinks that point back into this
# repo, restoring any .bak that install.sh set aside.
#
# It does NOT remove Homebrew or the Brewfile dependencies — those live in the
# machine's shared prefix and may be used by other users. To drop the deps too,
# run `brew bundle cleanup --file="$(dirname "$0")/Brewfile"` yourself.
#
# Idempotent — re-running is a no-op once the blocks/symlinks are gone.
#
#   cd toolbelt && ./uninstall.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BEGIN="# >>> tylew/toolbelt >>>"
END="# <<< tylew/toolbelt <<<"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

# unhook DEST — delete the guarded block (markers inclusive) from DEST, if present.
unhook() {
  local dest="$1"
  [ -f "$dest" ] || return 0
  if grep -qF "$BEGIN" "$dest"; then
    info "unhook $dest"
    # Match markers as substrings: install.sh appends "   (managed by …)" after
    # the BEGIN marker, so an exact-line match ($0==b) would miss it.
    awk -v b="$BEGIN" -v e="$END" '
      index($0,b) {skip=1; next}
      index($0,e) {skip=0; next}
      skip {next}
      {print}
    ' "$dest" > "$dest.tmp" && mv "$dest.tmp" "$dest"
  else
    info "ok    $dest has no toolbelt block"
  fi
}

# ── Unhook the config from existing dotfiles ──
unhook "$HOME/.zshenv"
unhook "$HOME/.zshrc"

# ── Remove skill symlinks that point into THIS repo (leave others untouched) ──
if [ -d "$REPO/skills" ]; then
  SKILLS_DIR="$HOME/.claude/skills"
  for src in "$REPO/skills"/*/; do
    [ -d "$src" ] || continue
    src="${src%/}"
    dest="$SKILLS_DIR/$(basename "$src")"
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
      rm "$dest"
      info "removed skill symlink $dest"
      if [ -e "$dest.bak" ] || [ -L "$dest.bak" ]; then
        mv "$dest.bak" "$dest"
        info "restored $dest.bak -> $dest"
      fi
    fi
  done
fi

info "Done. Open a new shell (or run: exec zsh)."
