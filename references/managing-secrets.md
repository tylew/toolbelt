# Managing secrets on this machine

Secret **values** live as `NAME='value'` lines in one per-machine file:

```
$TOOLBELT_SECRETS_ENV    # default ~/.config/toolbelt/secrets.env, mode 600
```

`~/.zshenv` sources it with `set -a`, so every name is exported to **every**
shell — interactive, `ssh host <cmd>`, cron, launchd, and the non-interactive
shells that spawn MCP servers. The file is never committed.

## Commands

```sh
store-secret OPENROUTER_API_KEY   # prompts with echo off, saves + exports now
get-secret   OPENROUTER_API_KEY   # prints the value
list-secrets                      # names only, never values
delete-secret OPENROUTER_API_KEY  # removes it
```

Prefer the no-value form. `store-secret NAME value` works for scripts but puts
the secret in shell history and in `argv`, where `ps` can read it.

Values are quoted with zsh's `${(qq)}` flag, so any byte survives a round trip —
quotes, `$(...)`, backticks and spaces are stored literally and never evaluated.

After adding a secret, open a new shell, then **fully restart** any MCP client:
servers read the environment once, at launch.

## Why not the macOS Keychain

This used to store values with `security add-generic-password`. It does not work
on a headless Mac, and the failure is not fixable by configuration.

From an SSH session the security session is `Background`, not `Aqua`:

```
$ ssh localhost 'launchctl managername; security find-generic-password -s NAME -w; echo $?'
Background
36                      # errSecInteractionNotAllowed
```

Every read fails with exit 36 regardless of the item's ACL, because the login
keychain is only reachable from the GUI session. Since the loader runs on every
shell startup, this broke `ssh` commands, cron jobs and MCP servers.

The old helper also passed `-T ""`, which grants the ACL to *no* application.
Locally that made reads block forever on an authorization dialog rather than
fail:

```
security add-generic-password -s X -w v -T ""   # then:
security find-generic-password -s X -w          # hangs on a GUI prompt
```

Unlocking the keychain from the SSH session is not a way out either: it needs
the keychain password in plaintext to open the store that holds your secrets.

## Tradeoff

Values are plaintext at rest, protected by file permissions (600) and by
whatever disk encryption the machine has. Check with `fdesetup status` — on a
headless box FileVault is often deliberately off, since it otherwise halts at a
pre-boot unlock screen with no network after an unattended reboot.

This is the same posture as the credentials many tools already keep on disk
(`~/.aws/credentials`, `~/.docker/config.json`, gh's token). If you need secrets
encrypted at rest on this machine, the file is the wrong tool — use an external
secret manager that authenticates over the network instead.
