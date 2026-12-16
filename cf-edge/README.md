# cf-edge

One declarative file (`edge.yaml`) that puts any of my machines, macOS or Linux,
behind Cloudflare:

- **A remotely-managed tunnel per machine.** The machine holds only its tunnel
  token, in a mode-600 file. It has no `cert.pem`, no credentials JSON and no
  local `config.yml`. Ingress lives in Cloudflare and is set by `cf-edge apply`.
- **Cloudflare-issued client certificates** (zone-level mTLS on the Free plan,
  up to 100 per zone) as a device gate in front of selected hostnames.

```
cf-edge/
  cf-edge              the CLI (python3, stdlib only; plus the openssl CLI for device keys)
  edge.example.yaml    template; copy to edge.yaml (gitignored)
  templates/           launchd plist (macOS) and systemd --user unit (Linux)
  tests/               offline tests against a fake Cloudflare API
```

**Why Python and not bash+curl+jq:** edge.yaml needs a parser, `plan` is a
three-way diff (declared vs live vs not ours), and the safety invariants need
tests that mock the HTTP layer. All of that is short in Python and painful in
bash. It uses the stdlib only, so it runs with any `python3` on macOS and Linux
and needs no `pip install`. That is why a small YAML-subset parser is built in.

## Setup

1. **API token.** Create a Cloudflare API token with:
   - Account: *Cloudflare Tunnel: Edit*, *Access: Apps and Policies: Edit*
   - Zone (pl4m.com): *Zone: Read*, *DNS: Edit*, *SSL and Certificates: Edit*, *Zone WAF: Edit*

   Store it as a toolbelt secret (mode-600 env file, see
   [`references/managing-secrets.md`](../references/managing-secrets.md)). Use
   the no-value form so the token never reaches shell history:
   ```sh
   store-secret CLOUDFLARE_API_TOKEN
   ```
   cf-edge reads `$CLOUDFLARE_API_TOKEN`. If it isn't set, cf-edge falls back to
   the secrets file directly. It never prints the token.
2. `cp edge.example.yaml edge.yaml` and fill in `account_id`, machines and devices.
   Use `--config PATH` or `$CF_EDGE_CONFIG` to keep it somewhere else.
3. `./cf-edge plan`, review, then `./cf-edge apply`. `./cf-edge apply --dry-run`
   prints the exact HTTP requests without sending any of them.

Tests: `python3 -m unittest discover -s cf-edge/tests` (fully offline).

## edge.yaml

```yaml
account_id: ...
zone: pl4m.com
machines:
  studio:
    # tunnel: hermes     # optional; defaults to the machine name
    services:
      - { hostname: hermes.pl4m.com, origin: http://127.0.0.1:9120, auth: access }
devices: [tyler-iphone, trl-fedora]
```

| `auth` | Client cert | Access login |
|---|---|---|
| `access` | no | yes (current behaviour) |
| `cert+access` | required | yes |
| `cert` | required | **removed**; plan/apply print a loud warning because there is no login fallback |

Origins should be `127.0.0.1`. A `0.0.0.0` or non-loopback origin gets a warning,
because anything that can reach it directly bypasses Cloudflare.

## What `apply` does

In order, gates first, so a hostname is never briefly public:

1. Creates each machine's tunnel (`config_src: cloudflare`) if needed and `PUT`s its
   ingress. The ingress always ends with a catch-all `http_status:404`.
2. Sets the zone's client-cert hostname associations to the `cert` and `cert+access` hostnames.
3. Maintains one WAF custom rule, described `cf-edge-mtls`, that blocks
   `not cf.tls_client_auth.cert_verified or cf.tls_client_auth.cert_revoked`, scoped
   with `http.host in {...}` to exactly those hostnames. With no cert
   hostnames, the rule is deleted.
4. Upserts a proxied CNAME `<host> → <tunnel-id>.cfargotunnel.com` per service.
5. Deletes the Access app for `auth: cert` hostnames, but only an app whose
   *only* domain is that hostname.

### Ownership (the important part)

pl4m.com also serves the marketing site and hosty. cf-edge **only** changes:

- tunnels whose name is declared;
- DNS records, client-cert associations and Access apps for declared hostnames;
- the WAF rule described `cf-edge-mtls`. Other rules in the ruleset are left
  alone: cf-edge adds, patches and deletes its own rule by id.

Everything else is listed under *Not declared in edge.yaml* in `plan` and never
modified. Because the hostname-association API replaces the whole list,
undeclared hostnames already in that list are sent back unchanged.

`apply` refuses to run (and changes nothing) when:
- a declared tunnel is locally managed (migrate it first, see below);
- an `access` or `cert+access` hostname has no Access app covering it. cf-edge
  doesn't create Access apps, and it won't publish one of these hostnames
  unprotected;
- a non-CNAME record already exists for a declared hostname.

Removing a service from edge.yaml takes it out of the tunnel's ingress (that
hostname then gets a 404). Its DNS record is no longer declared, so it is left
in place and reported; delete it by hand.

## Onboarding a machine

```sh
# add it under machines: in edge.yaml, then
./cf-edge plan && ./cf-edge apply
# on the machine itself:
./cf-edge machine install <name> --dry-run     # shows exactly what it will write/run
./cf-edge machine install <name>
```

`machine install` fetches the tunnel token and writes it to
`~/.config/cf-edge/<name>.token` (mode 600). It then installs:

- **macOS:** `~/Library/LaunchAgents/ai.hermes.cloudflared.plist`, loaded with
  `launchctl bootstrap gui/$UID`. Logs go to `~/Library/Logs/cf-edge/`.
- **Linux:** `~/.config/systemd/user/cf-edge-cloudflared.service`, enabled and
  restarted with `systemctl --user`. Run `sudo loginctl enable-linger $USER` so it
  keeps running while you're logged out.

Both run `cloudflared tunnel run --token-file <file>`, so the token never
appears in argv or `ps`. This needs a cloudflared new enough to have
`--token-file`; install checks for it. If a different plist or unit is already
there, install backs it up to `*.cf-edge-backup`.

## Onboarding a device

```sh
# add it under devices: in edge.yaml, then on any machine:
./cf-edge device enroll tyler-iphone
```

The RSA key and CSR are generated **locally** with `openssl` in
`~/.config/cf-edge/devices/<name>/` (dir 700, key 600). **Only the CSR** is sent
to `POST /zones/{id}/client_certificates`. The returned cert is saved next to the
key, and enroll prints install steps:

- **macOS:** `security import key.pem` and `cert.pem` into
  `~/Library/Keychains/login.keychain-db`. Use the login keychain, never "Local Items".
- **iOS/iPadOS:** AirDrop `<name>.mobileconfig`, then install it from Settings.
  The embedded `.p12` uses legacy `PBE-SHA1-3DES` with a SHA-1 MAC, because iOS
  can't parse OpenSSL 3's default PBES2/AES. The passphrase is in `p12.pass` and
  is not embedded in the profile.
- **Linux:** `curl --cert cert.pem --key key.pem`; import the `.p12` into
  Chrome's NSS database (`pk12util`) or Firefox.

When enrolling a phone, run enroll on a trusted machine, move the
`.mobileconfig` over, and delete the local copy once it's installed.

## Revoking

```sh
./cf-edge device revoke tyler-iphone --dry-run
./cf-edge device revoke tyler-iphone
```

Revokes every active cert whose CN is the device name, plus the one recorded
locally, then removes the local key material. The WAF rule also blocks
`cf.tls_client_auth.cert_revoked`. Remove the device from `devices:` afterwards.
Otherwise `plan` lists it under *Devices without an active certificate*.

## Migrating this Mac (studio)

Don't run these blindly; they're the plan for Hermes to apply after review.

**Today:** the `hermes` tunnel (id `19c9bce0…`) is *locally managed*. It runs
from a local config.yml and credentials JSON, and it runs **twice** on this Mac:

- `/Library/LaunchDaemons/com.cloudflare.cloudflared.plist` (system daemon, from `cloudflared service install`)
- `~/Library/LaunchAgents/ai.hermes.cloudflared.plist` (user agent)

Two connectors on one tunnel is harmless (they act as replicas), and the
migration uses that to avoid an outage.

### Option A (recommended): migrate the existing tunnel in the dashboard

This keeps the tunnel id, so the DNS records don't change.

1. Zero Trust → Networks → Tunnels → `hermes` → **Migrate**. This is one-way: it
   copies the local ingress into Cloudflare and makes the tunnel remotely managed.
   Running connectors keep serving throughout.
2. In edge.yaml, set `tunnel: hermes` under `studio`. `./cf-edge plan` should show
   little or no ingress change for studio, and the existing CNAMEs should match.
   Then `./cf-edge apply`.
3. `./cf-edge machine install studio` replaces the user agent with the
   token-based one. During that restart the **system daemon keeps serving**, so
   there's no gap.
4. Confirm the new connector is up (dashboard → tunnel → Connectors, or
   `~/Library/Logs/cf-edge/cloudflared.log` shows "Registered tunnel connection").
5. **Remove the system daemon:**
   ```sh
   sudo launchctl bootout system/com.cloudflare.cloudflared
   sudo rm /Library/LaunchDaemons/com.cloudflare.cloudflared.plist
   ```
   (`sudo cloudflared service uninstall` does the same.)
6. Delete the raw credentials that were copied around by hand: `~/.cloudflared/cert.pem`,
   `~/.cloudflared/19c9bce0…json`, `~/.cloudflared/config.yml` (and
   `/etc/cloudflared/` if the daemon used it), plus any copies on other machines.

### Option B: new tunnel, then cut DNS over

1. Add `studio` to edge.yaml with **no services yet** and run `./cf-edge apply`.
   This creates a new, empty remotely-managed tunnel `studio`.
2. `./cf-edge machine install studio`. The new connector comes up. The system
   daemon keeps serving the old `hermes` tunnel meanwhile.
3. Add the services and run `./cf-edge apply`. This sets the ingress and PATCHes
   each CNAME from `19c9bce0….cfargotunnel.com` to the new tunnel. The CNAMEs
   are proxied, so the switch takes effect immediately.
4. Verify, remove the system daemon (step A5), delete the old `hermes` tunnel in
   the dashboard, and delete the credentials (step A6).

### `lk-hermes`

`lk-hermes` is unused. `plan` lists it under *Not declared* and cf-edge never
deletes it. Confirm it has no connectors and no CNAMEs pointing at it, then
delete it in Zero Trust → Networks → Tunnels.

## Caveats

- Only **account-level** Access apps are read. A zone-level Access app counts as
  undeclared and is never touched.
- The `cf-edge-mtls` rule is appended to the zone's custom-rules phase. A rule
  earlier in that phase that skips custom rules would bypass it; check the order in
  the dashboard if you add such rules.
- Client certs use Cloudflare's managed CA (no BYO CA). On the Free plan that
  means up to 100 certs per zone.
