# toolbelt-env.zsh — sourced from ~/.zshenv, which runs for EVERY zsh
# invocation: login, interactive, AND non-interactive/script shells. Anything
# exported here is therefore visible to scripts, `ssh host <cmd>`, cron, launchd
# and MCP servers — not just interactive terminals. That is why secret loading
# lives here rather than in the interactive config.

# Silence zoxide's doctor false positive. With `alias cd=z` (toolbelt.zsh),
# zoxide's doctor warns in non-interactive shells (ssh <cmd>, scripts, agent
# harnesses) where its chpwd hook isn't wired up — even though `zoxide init` is
# already last in toolbelt.zsh. Setting this here (env, every shell) covers them.
export _ZO_DOCTOR=0

# ── Load secrets ──
# Secrets live as NAME='value' lines in a per-machine file (mode 600) that is
# never committed:
#   $TOOLBELT_SECRETS_ENV   (default ~/.config/toolbelt/secrets.env)
# Manage it with store-secret / delete-secret / list-secrets
# (functions/secrets.zsh). `set -a` marks everything the file defines for
# export, so a plain NAME=value line becomes an exported env var.
#
# This replaced a macOS Keychain lookup, which cannot work on a headless Mac:
# from an SSH session (`launchctl managername` = "Background") every
# `security find-generic-password` fails with errSecInteractionNotAllowed
# (exit 36) no matter what ACL the item carries. Because this file runs on every
# shell startup, that failure hit ssh commands, cron jobs and MCP servers.
: ${TOOLBELT_SECRETS_ENV:=${XDG_CONFIG_HOME:-$HOME/.config}/toolbelt/secrets.env}
if [ -r "$TOOLBELT_SECRETS_ENV" ]; then
  set -a
  . "$TOOLBELT_SECRETS_ENV"
  set +a
fi

# ── Secret helpers ──
# store-secret / get-secret / list-secrets / delete-secret are defined HERE, not
# in toolbelt.zsh, so they exist in NON-interactive shells too. A non-interactive
# zsh reads ~/.zshenv but never ~/.zshrc, so anything defined there is missing
# from `ssh host <cmd>`, from scripts, and from Claude Code's `!` prefix — which
# is exactly where you want to add a secret without it reaching a transcript.
_toolbelt_env_dir="${${(%):-%x}:A:h}"
[ -r "$_toolbelt_env_dir/functions/secrets.zsh" ] && . "$_toolbelt_env_dir/functions/secrets.zsh"
unset _toolbelt_env_dir

# ── Non-secret identity/config (safe to keep in the file) ──
# export EMAIL_ADDRESS="you@example.com"
# export EMAIL_IMAP_HOST="imap.gmail.com"
# export EMAIL_IMAP_PORT="993"
