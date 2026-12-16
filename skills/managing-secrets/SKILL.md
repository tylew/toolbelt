---
name: managing-secrets
description: Use when storing, retrieving, rotating, or loading an API key / token / secret on this machine — e.g. a config or .mcp.json references a ${VAR} that isn't set, an MCP server or CLI fails to authenticate for lack of an env var, or the user wants to save/list/delete a secret. This machine loads secrets from a mode-600 env file via the toolbelt.
---

# Managing secrets

Secrets live as `NAME='value'` lines in a single per-machine file, `~/.config/toolbelt/secrets.env` (mode 600, never committed). `~/.zshenv` sources it with `set -a` on **every** shell — interactive, `ssh host <cmd>`, cron, launchd, and the ones that spawn MCP servers. These helpers maintain the file — never hand-edit `~/.zshenv`.

## Commands

| Task | Command |
|---|---|
| Save / rotate + export | `store-secret NAME` (prompts for value) |
| Print a value | `get-secret NAME` |
| Remove | `delete-secret NAME` |
| List names (never values) | `list-secrets` |

`store-secret NAME` with **no value** prompts with echo off, so the secret never lands in shell history or `argv`. A positional `store-secret NAME value` still works for scripts.

To satisfy a config's `${SOME_KEY}`: `store-secret SOME_KEY`, open a new shell, then **fully restart** the client (MCP servers read env at launch). Keep `${VAR}` in the config — never inline the secret.

## Why a file and not the Keychain

This used to use the macOS Keychain. That cannot work on a headless Mac: from an SSH session (`launchctl managername` → `Background`) every `security find-generic-password` fails with `errSecInteractionNotAllowed` (exit 36), whatever ACL the item carries — the login keychain is only reachable from the Aqua GUI session. Because the loader runs on every shell startup, that broke `ssh` commands, cron jobs and MCP servers. Don't reintroduce it.

**Tradeoff:** values are plaintext at rest, guarded by file permissions. Treat the file as sensitive; never `cat` it into a transcript or a log.

## Security

- The value must not pass through you. **Give the user the command to run themselves** — never execute `store-secret` with a real value or ask them to paste it into chat.
- Prefer the no-value form so nothing is captured anywhere: in Claude Code, `! store-secret SOME_KEY` runs in-session and prompts them for the value.
- `list-secrets` is read-only and safe. `get-secret` **prints a secret value** — only run it when the user explicitly asks, and never into a shared log.
