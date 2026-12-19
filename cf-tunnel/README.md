# cf-tunnel

Hub-driven Cloudflare tunnels. One script, python3 stdlib only.

Run it on the hub, as `cf-tunnel/cf-tunnel`, or symlink it onto your PATH:
`ln -s "$PWD/cf-tunnel/cf-tunnel" ~/.local/bin/`.

## Model

- **One hub** (the Mac Studio, `studio` on the tailnet) holds the Cloudflare API
  token. It reads `CLOUDFLARE_API_TOKEN`, `CF_ACCOUNT_ID` and `CF_ZONE` (default
  `pl4m.com`) from the toolbelt secrets file
  ([`managing-secrets.md`](../references/managing-secrets.md)):
  `store-secret CLOUDFLARE_API_TOKEN` and so on, on the hub only. The token needs
  *Account: Cloudflare Tunnel Edit*, *Access: Apps and Policies Edit* and
  *Zone: DNS Edit*.
- **Every machine**, the hub included, runs one **remotely-managed** tunnel named
  after itself. It holds only that tunnel's token, in
  `~/.config/cloudflared-hermes/token` (mode 600), and runs
  `cloudflared tunnel run --token-file …` as the LaunchAgent
  `ai.hermes.cloudflared` (macOS) or the systemd unit `cloudflared-hermes.service`
  (Linux). See [`templates/`](./templates).
- **Cloudflare is the source of truth** for hostname → port. There is no local
  `config.yml` and no manifest in this repo.

The hub reaches the other machines with `ssh` over the tailnet. The tunnel token
goes over ssh's stdin, never in argv. The API token never leaves the hub.

Every command that changes something takes `--dry-run`.

## Onboard a machine

```sh
cf-tunnel add studio --local            # the hub itself
cf-tunnel add trl-fedora                # ssh trl-fedora (or --ssh [user@]<tailnet-host>)
```

This creates the tunnel (or reuses it), installs cloudflared if it's missing,
writes the token, installs and starts the service, then waits until Cloudflare
sees the connection. Running it again changes nothing. It refuses if another
cloudflared service is installed on that machine, including
`/Library/LaunchDaemons/com.cloudflare.cloudflared.plist`, and prints how to
remove it.

## Publish a hostname

```sh
cf-tunnel route studio grafana.pl4m.com 3000          # -> http://127.0.0.1:3000
cf-tunnel route studio nas.pl4m.com http://192.168.1.5:5000   # warns: not loopback
```

This adds the ingress rule (the `http_status:404` catch-all stays last), makes
sure an Access app protects the hostname, and upserts the proxied CNAME. If no
Access app exists, it copies the policies from `--access-like` (default
`my.pl4m.com`). The Access app is created before the DNS record. Then it checks
that `curl -sI -H 'Accept: text/html' https://<hostname>` returns a 302 to
`*.cloudflareaccess.com`, or a 401 with `WWW-Authenticate: Cloudflare-Access …`
(how an app with Managed OAuth answers non-browser clients). A 401 without that
challenge counts as unprotected. If the check fails, it removes the DNS record
and exits non-zero.

The check resolves the name through 1.1.1.1 (DoH, or `dig @1.1.1.1`) and pins
curl to that address, because the hub's own resolver often negative-caches a
brand-new name for minutes. If the name still doesn't resolve after the retries,
nothing is public yet: the record stays only if the API shows an Access app with
a policy covering the hostname, and `route` warns you to re-check later.
Otherwise it rolls back as above.

It only touches the hostname you name. It won't overwrite a record that isn't a
tunnel CNAME (the zone also serves the marketing site and hosty), and it won't
take a hostname from another tunnel without `--replace`.

## Revoke

```sh
cf-tunnel unroute studio grafana.pl4m.com [--delete-access]
cf-tunnel rm trl-fedora                 # uninstall over ssh, then delete the tunnel
cf-tunnel rm lk-hermes                  # unused tunnel: no machine to touch
cf-tunnel ls
```

`unroute` deletes the CNAME only if it points at that machine's tunnel. It keeps
the Access app unless you pass `--delete-access`, and keeps it even then while any
DNS record for the name remains. Like `route`, it removes only the rule without a
path; `--all-paths` removes the path-scoped rules too. `rm` refuses while any hostname
still routes to the tunnel, unless you pass `--force`. Even with `--force`, it
leaves DNS records and Access apps alone.

The old, unused `lk-hermes` tunnel can be deleted with `cf-tunnel rm lk-hermes`.

## Migrate the existing tunnels

Two tunnels are still locally managed: the hub's `hermes` and the Voltus Mac's
`voltus-hermes`. `cf-tunnel migrate` prints a runbook. It doesn't run anything.

```sh
cf-tunnel migrate studio --from hermes --local
cf-tunnel migrate <voltus-machine> --from voltus-hermes
```

The runbook has five steps:

1. Click Migrate in the dashboard. The running connector keeps serving.
2. Rename the tunnel after the machine. The tunnel ID and its CNAMEs stay the same.
3. Hand over to the new service with overlapping replicas, so there's no downtime:
   start a temporary foreground connector, remove the old service, run
   `cf-tunnel add`, then stop the temporary connector.
4. Delete the old credentials JSON, `cert.pem` and `config.yml`.
5. Verify the tunnel and its hostnames.

## Tests

Offline. HTTP and ssh are faked.

```sh
python3 -m unittest discover -s cf-tunnel/tests -v
```

Each hard invariant has a test that fails without it. The tests cover: touching
only the named records, Access before DNS with rollback, tokens never in
argv/output/env, an idempotent `add`, and one service per tunnel.
