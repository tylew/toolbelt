# File-backed secret helpers (see references/managing-secrets.md).
#
# Model: secrets live as NAME='value' lines in a single per-machine file,
#   $TOOLBELT_SECRETS_ENV   (default ~/.config/toolbelt/secrets.env)
# created mode 600 and never committed. toolbelt-env.zsh sources it from
# ~/.zshenv, so every shell — interactive, `ssh host <cmd>`, cron, launchd, and
# MCP servers — gets the exports with no prompt and no GUI.
#
#   store-secret [--tty] NAME [value]   save + export now
#   get-secret   NAME                   print one secret's value
#   delete-secret NAME                  remove it
#   list-secrets                        list NAMES only (never values)
#
# Prefer `store-secret NAME` with NO value: it prompts with echo off, so the
# secret never lands in shell history or in the process argv where `ps` sees it.
#
# WHY NOT THE KEYCHAIN: this used to store values via `security
# add-generic-password`. That cannot work on a headless Mac. From an SSH session
# (launchctl managername = "Background") every read fails with
# errSecInteractionNotAllowed (exit 36) — the login keychain is unreachable
# outside the Aqua GUI session, whatever the item's ACL. Since the loader runs on
# EVERY shell startup, that broke ssh commands, cron and MCP servers. The old
# code also passed `-T ""`, granting the ACL to no application at all, which made
# even local reads block forever on an authorization dialog.
#
# TRADEOFF: values are plaintext at rest, protected by file permissions (600).
# On a machine with FileVault off this is readable by anyone with the disk. It is
# the same posture as the ~/.aws, ~/.docker and gh credentials already on disk.

: ${TOOLBELT_SECRETS_ENV:=${XDG_CONFIG_HOME:-$HOME/.config}/toolbelt/secrets.env}

# Warn once if a machine still has the old Keychain-era manifest lying around.
: ${TOOLBELT_SECRETS:=${XDG_CONFIG_HOME:-$HOME/.config}/toolbelt/secrets}
if [[ -r "$TOOLBELT_SECRETS" && ! -e "$TOOLBELT_SECRETS_ENV" ]]; then
  print -u2 "toolbelt: found legacy Keychain manifest ${TOOLBELT_SECRETS/#$HOME/~}."
  print -u2 "toolbelt: values are NOT migrated automatically (the Keychain may be unreadable headless)."
  print -u2 "toolbelt: re-add each with: store-secret NAME"
fi

# _toolbelt-secrets-init — ensure the file exists with tight permissions.
_toolbelt-secrets-init() {
  local dir="${TOOLBELT_SECRETS_ENV:h}"
  [[ -d "$dir" ]] || mkdir -p -m 700 "$dir" || return 1
  if [[ ! -e "$TOOLBELT_SECRETS_ENV" ]]; then
    (umask 077; : >| "$TOOLBELT_SECRETS_ENV") || return 1
  fi
  chmod 600 "$TOOLBELT_SECRETS_ENV" 2>/dev/null
  return 0
}

# _toolbelt-sq VALUE — single-quote VALUE for safe re-sourcing by the shell.
# Uses zsh's (qq) expansion flag, which emits a correctly single-quoted string
# (embedded quotes become '\'') — correct by construction, unlike hand-rolled
# escaping.
_toolbelt-sq() { print -r -- "${(qq)1}"; }

store-secret() {
  local mode=tty
  while [[ "$1" == -* ]]; do
    case "$1" in
      --tty|--terminal) mode=tty ;;
      --gui)            mode=tty ;;   # accepted for back-compat; no GUI when headless
      -h|--help) echo "usage: store-secret [--tty] NAME [value]"; return 0 ;;
      --) shift; break ;;
      *)  echo "store-secret: unknown option $1" >&2; return 2 ;;
    esac
    shift
  done
  local name="$1" value="$2"
  [[ -n "$name" ]] || { echo "usage: store-secret [--tty] NAME [value]" >&2; return 2; }
  [[ "$name" =~ '^[A-Za-z_][A-Za-z0-9_]*$' ]] \
    || { echo "store-secret: NAME must be a valid env-var name (got: $name)" >&2; return 2; }

  if [[ -z "$value" ]]; then
    printf 'Value for %s (hidden): ' "$name" >&2
    read -rs value
    printf '\n' >&2
  fi
  [[ -n "$value" ]] || { echo "store-secret: empty value, nothing saved" >&2; return 2; }

  _toolbelt-secrets-init || { echo "store-secret: cannot create ${TOOLBELT_SECRETS_ENV}" >&2; return 1; }

  # Rewrite atomically: drop any existing entry for NAME, append the new one.
  local tmp="${TOOLBELT_SECRETS_ENV}.tmp.$$"
  ( umask 077
    grep -vE "^${name}=" "$TOOLBELT_SECRETS_ENV" 2>/dev/null > "$tmp" || true
    printf '%s=%s\n' "$name" "$(_toolbelt-sq "$value")" >> "$tmp"
  ) || { rm -f "$tmp"; return 1; }
  chmod 600 "$tmp" && mv -f "$tmp" "$TOOLBELT_SECRETS_ENV" || { rm -f "$tmp"; return 1; }

  export "$name=$value"
  echo "✅ Saved $name (${TOOLBELT_SECRETS_ENV/#$HOME/~}, mode 600)"
}

# get-secret NAME — print the stored value. Reads in a subshell so sourcing the
# file cannot clobber the caller's environment.
get-secret() {
  local name="$1"
  [[ -n "$name" ]] || { echo "usage: get-secret NAME" >&2; return 2; }
  [[ -r "$TOOLBELT_SECRETS_ENV" ]] || return 1
  ( set -a; . "$TOOLBELT_SECRETS_ENV" 2>/dev/null; set +a
    [[ -n "${(P)name}" ]] || exit 1
    printf '%s' "${(P)name}" )
}

delete-secret() {
  local name="$1"
  [[ -n "$name" ]] || { echo "usage: delete-secret NAME" >&2; return 2; }
  if [[ -f "$TOOLBELT_SECRETS_ENV" ]]; then
    local tmp="${TOOLBELT_SECRETS_ENV}.tmp.$$"
    # `|| true`: grep -v exits 1 when NO lines match (deleting the last secret),
    # which would otherwise abort the chain and silently keep the old file.
    ( umask 077; grep -vE "^${name}=" "$TOOLBELT_SECRETS_ENV" > "$tmp" || true ) \
      && chmod 600 "$tmp" && mv -f "$tmp" "$TOOLBELT_SECRETS_ENV" || rm -f "$tmp"
  fi
  unset "$name"
  echo "🗑️  Deleted $name (${TOOLBELT_SECRETS_ENV/#$HOME/~})"
}

# list-secrets — NAMES only. Never prints values.
list-secrets() {
  if [[ -r "$TOOLBELT_SECRETS_ENV" ]]; then
    local n
    n=$(grep -cE '^[A-Za-z_][A-Za-z0-9_]*=' "$TOOLBELT_SECRETS_ENV" 2>/dev/null)
    if [[ "$n" -gt 0 ]]; then
      grep -oE '^[A-Za-z_][A-Za-z0-9_]*' "$TOOLBELT_SECRETS_ENV" 2>/dev/null
      return 0
    fi
  fi
  echo "(no secrets registered)"
}
