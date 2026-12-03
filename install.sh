#!/usr/bin/env bash
# Per-user bootstrap: installs the Brewfile deps into the machine's shared
# Homebrew, then hooks the toolbelt shell config into your EXISTING dotfiles
# without replacing them. It appends a small guarded `source` block to ~/.zshrc
# and ~/.zshenv, so whatever the machine already defines (PATH, dep inits, work
# config) stays put and the toolbelt layers on top. Idempotent — re-running is a
# no-op if the block is already present. Uninstall with ./uninstall.sh.
#
# Multi-user / non-root: this script needs NO privileges. It uses the standard
# shared Homebrew prefix (/opt/homebrew on Apple Silicon, /usr/local on Intel)
# that an admin installs ONCE per machine — it never runs the official installer
# (that needs sudo) and never falls back to an unsupported $HOME/homebrew prefix.
#
#   git clone https://github.com/tylew/toolbelt && cd toolbelt && ./install.sh
#
# By default it installs everything. Pass component flags to install only some
# parts — e.g. `./install.sh --iterm` for just the iTerm2 config. See --help.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIGS="$REPO/configs"
BEGIN="# >>> tylew/toolbelt >>>"
END="# <<< tylew/toolbelt <<<"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

usage() {
  cat <<'EOF'
Usage: ./install.sh [components...]

With no arguments, installs everything. Pass one or more component flags to
install only those parts:

  --deps      Brewfile formulae + user-level casks (needs no admin)
  --shell     hook the zsh config into ~/.zshrc and ~/.zshenv
  --iterm     copy iTerm2 preferences into ~/Library/Preferences
  --tmux      symlink tmux.conf into ~/.config/tmux
  --yazi      symlink yazi configs into ~/.config/yazi
  --skills    symlink skills into ~/.claude/skills
  --bin       symlink bin/ scripts into ~/.local/bin
  --admin     GUI app casks (Brewfile.admin) — needs admin; NOT in --all
  --all       everything privilege-free (the default; excludes --admin)
  -h, --help  show this help

Examples:
  ./install.sh                 # full privilege-free setup
  ./install.sh --iterm         # just the iTerm2 config
  ./install.sh --shell --deps  # shell config + Brewfile deps
  ./install.sh --admin         # GUI apps (run once by an admin)
EOF
}

# ── Parse args: enable selected components (default = all) ──
# do_admin is intentionally excluded from the no-arg default and --all: GUI app
# casks need admin, and the default run must stay privilege-free. Pass --admin.
do_deps=false do_shell=false do_iterm=false do_tmux=false do_yazi=false do_skills=false do_bin=false do_admin=false
if [ "$#" -eq 0 ]; then
  do_deps=true do_shell=true do_iterm=true do_tmux=true do_yazi=true do_skills=true do_bin=true
else
  for arg in "$@"; do
    case "$arg" in
      --deps)   do_deps=true ;;
      --shell)  do_shell=true ;;
      --iterm)  do_iterm=true ;;
      --tmux)   do_tmux=true ;;
      --yazi)   do_yazi=true ;;
      --skills) do_skills=true ;;
      --bin)    do_bin=true ;;
      --admin)  do_admin=true ;;
      --all)    do_deps=true do_shell=true do_iterm=true do_tmux=true do_yazi=true do_skills=true do_bin=true ;;
      -h|--help) usage; exit 0 ;;
      *) printf 'Unknown option: %s\n\n' "$arg" >&2; usage >&2; exit 2 ;;
    esac
  done
fi

# hook DEST FRAGMENT — append a guarded `source FRAGMENT` block to DEST, once.
hook() {
  local dest="$1" fragment="$2"
  touch "$dest"
  if grep -qF "$BEGIN" "$dest"; then
    # Refresh the path in case the repo moved; leave everything else untouched.
    if ! grep -qF "source \"$fragment\"" "$dest"; then
      info "updating toolbelt block in $dest"
      # Rewrite just the line between the markers.
      # Match markers as substrings — the BEGIN line carries a trailing
      # "   (managed by …)" comment, so $0==b would never match.
      awk -v b="$BEGIN" -v e="$END" -v line="source \"$fragment\"" '
        index($0,b) {print; print line; skip=1; next}
        index($0,e) {skip=0}
        skip {next}
        {print}
      ' "$dest" > "$dest.tmp" && mv "$dest.tmp" "$dest"
    else
      info "ok    $dest already hooked"
    fi
    return
  fi
  info "hook  $dest -> $fragment"
  {
    printf '\n%s   (managed by install.sh — edit the repo, not this block)\n' "$BEGIN"
    printf 'source "%s"\n' "$fragment"
    printf '%s\n' "$END"
  } >> "$dest"
}

# resolve_brew — print the path to the machine's standard shared Homebrew
# (/opt/homebrew on Apple Silicon, /usr/local on Intel, else whatever `brew` is
# on PATH), or return non-zero if none is found. Homebrew itself is a one-time,
# admin-installed prerequisite — this script never installs it and never creates
# an unsupported $HOME/homebrew prefix.
resolve_brew() {
  local cand
  for cand in /opt/homebrew/bin/brew /usr/local/bin/brew "$(command -v brew 2>/dev/null)"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then printf '%s\n' "$cand"; return 0; fi
  done
  return 1
}

# ── Dependencies: Brewfile (formulae + user-level casks; needs NO admin) ──
install_deps() {
  local brew_bin
  if ! brew_bin="$(resolve_brew)"; then
    cat >&2 <<'EOF'
==> Homebrew not found. An admin must install it ONCE and share it with all users:
      /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    Then share the prefix (use /usr/local instead of /opt/homebrew on Intel):
      sudo chgrp -R staff /opt/homebrew
      sudo chmod -R g+rwX /opt/homebrew
      sudo find /opt/homebrew -type d -exec chmod g+s {} +
    Then re-run ./install.sh — no privileges needed.
EOF
    exit 1
  fi
  eval "$("$brew_bin" shellenv)"
  info "Installing Brewfile dependencies…"
  "$brew_bin" bundle --file="$REPO/Brewfile" \
    || info "some Brewfile entries failed; continuing"
}

# ── Admin: GUI app casks from Brewfile.admin (needs admin) ──
# Apps install into /Applications, which a non-root user can't write — so these
# are NOT part of the default run. An admin installs them once (./install.sh
# --admin); on a shared machine they land in the shared prefix for everyone.
install_admin() {
  local brew_bin
  if ! brew_bin="$(resolve_brew)"; then
    info "skip  --admin: Homebrew not found (see install_deps handoff)"
    return
  fi
  eval "$("$brew_bin" shellenv)"
  info "Installing admin app casks (needs admin for /Applications)…"
  "$brew_bin" bundle --file="$REPO/Brewfile.admin"
}

# ── Shell: hook the config into existing dotfiles ──
install_shell() {
  hook "$HOME/.zshenv" "$CONFIGS/toolbelt-env.zsh"   # every shell (secrets)
  hook "$HOME/.zshrc"  "$CONFIGS/toolbelt.zsh"       # interactive shells
}

# ── iTerm2: copy the repo's plist into the standard prefs location ──
# iTerm2 reads it there on launch. One-way (repo -> machine): re-export into the
# repo to capture GUI changes. Existing prefs are backed up once. Quit iTerm2
# first so it doesn't overwrite the file on exit.
install_iterm() {
  local plist="$CONFIGS/iterm2/com.googlecode.iterm2.plist"
  local dest="$HOME/Library/Preferences/com.googlecode.iterm2.plist"
  [ -f "$plist" ] || { info "skip  no iTerm2 plist in repo"; return; }
  if [ -f "$dest" ] && [ ! -f "$dest.bak" ]; then
    cp "$dest" "$dest.bak"
    info "backup $dest -> $dest.bak"
  fi
  info "Installing iTerm2 preferences -> $dest"
  cp "$plist" "$dest"
  defaults read com.googlecode.iterm2 >/dev/null 2>&1 || true  # nudge cfprefsd to reload
}

# ── tmux: symlink the repo's tmux.conf into ~/.config/tmux ──
# Symlinked (not copied) so repo edits apply on the next reload. An existing
# real file is backed up to .bak once.
install_tmux() {
  local src="$CONFIGS/tmux.conf"
  [ -f "$src" ] || { info "skip  no tmux.conf in repo"; return; }
  local dest="$HOME/.config/tmux/tmux.conf"
  mkdir -p "$(dirname "$dest")"
  if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
    info "ok    tmux.conf already linked"
    return
  fi
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    mv "$dest" "$dest.bak"
    info "backup $dest -> $dest.bak"
  fi
  ln -s "$src" "$dest"
  info "tmux.conf -> $dest"
}

# ── yazi: symlink each config file into ~/.config/yazi ──
# Per-file (not whole-dir) so machine-local files (e.g. theme.toml) can coexist.
# An existing real file is backed up to .bak once.
install_yazi() {
  local srcdir="$CONFIGS/yazi"
  [ -d "$srcdir" ] || { info "skip  no yazi configs in repo"; return; }
  mkdir -p "$HOME/.config/yazi"
  local src dest
  for src in "$srcdir"/*.toml; do
    [ -f "$src" ] || continue
    dest="$HOME/.config/yazi/$(basename "$src")"
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
      info "ok    yazi/$(basename "$src") already linked"
      continue
    fi
    if [ -e "$dest" ] || [ -L "$dest" ]; then
      mv "$dest" "$dest.bak"
      info "backup $dest -> $dest.bak"
    fi
    ln -s "$src" "$dest"
    info "yazi/$(basename "$src") -> $dest"
  done
}

# ── Skills: symlink each skills/<name>/ into ~/.claude/skills ──
# Edits in the repo then take effect immediately. An existing real (non-symlink)
# skill dir of the same name is backed up first.
install_skills() {
  [ -d "$REPO/skills" ] || { info "skip  no skills/ in repo"; return; }
  local skills_dir="$HOME/.claude/skills"
  mkdir -p "$skills_dir"
  for src in "$REPO/skills"/*/; do
    [ -d "$src" ] || continue
    src="${src%/}"
    local dest="$skills_dir/$(basename "$src")"
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
      info "ok    skill $(basename "$src")"
    else
      if [ -e "$dest" ] || [ -L "$dest" ]; then
        mv "$dest" "$dest.bak"
        info "backup $dest -> $dest.bak"
      fi
      ln -s "$src" "$dest"
      info "skill $(basename "$src") -> $dest"
    fi
  done
}

# ── bin: symlink each executable in bin/ into ~/.local/bin ──
# ~/.local/bin is put on PATH by configs/toolbelt.zsh. Symlinked (not copied) so
# repo edits take effect immediately. An existing real file is backed up once.
install_bin() {
  [ -d "$REPO/bin" ] || { info "skip  no bin/ in repo"; return; }
  local dir="$HOME/.local/bin"
  mkdir -p "$dir"
  local src dest
  for src in "$REPO/bin"/*; do
    [ -f "$src" ] && [ -x "$src" ] || continue
    dest="$dir/$(basename "$src")"
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
      info "ok    bin/$(basename "$src") already linked"
      continue
    fi
    if [ -e "$dest" ] || [ -L "$dest" ]; then
      mv "$dest" "$dest.bak"
      info "backup $dest -> $dest.bak"
    fi
    ln -s "$src" "$dest"
    info "bin/$(basename "$src") -> $dest"
  done
}

$do_deps   && install_deps
$do_admin  && install_admin
$do_shell  && install_shell
$do_iterm  && install_iterm
$do_tmux   && install_tmux
$do_yazi   && install_yazi
$do_skills && install_skills
$do_bin    && install_bin

info "Done. Open a new shell (or run: exec zsh)."
