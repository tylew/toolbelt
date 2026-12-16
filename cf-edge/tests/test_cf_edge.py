"""Offline tests for cf-edge. Run: python3 -m unittest discover -s cf-edge/tests

All HTTP goes to FakeCloudflare (tests/fake_cloudflare.py); launchctl/systemctl
go to a recording runner. Nothing here touches the network or the real system.
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_cloudflare import ACCOUNT, ZONE_ID, FakeCloudflare  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("cf_edge", str(HERE.parent / "cf-edge"))
_spec = importlib.util.spec_from_loader("cf_edge", _loader)
cf = importlib.util.module_from_spec(_spec)
_loader.exec_module(cf)

API_TOKEN = "cf-api-SECRET-0123456789"
HAS_OPENSSL = shutil.which("openssl") is not None

BASE = f"""
account_id: {ACCOUNT}
zone: pl4m.com
machines:
  studio:
    services:
      - {{ hostname: hermes.pl4m.com, origin: http://127.0.0.1:9120, auth: access }}
      - {{ hostname: my.pl4m.com,     origin: http://127.0.0.1:8444, auth: cert+access }}
      - {{ hostname: a2a.pl4m.com,    origin: http://127.0.0.1:9900, auth: cert }}
  voltus:
    services:
      - hostname: voltus.pl4m.com
        origin: http://127.0.0.1:8080
devices: [tyler-iphone, trl-fedora]
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cf = FakeCloudflare()
        self.commands = []
        self.write_config(BASE)
        # Access apps exist for every access-gated hostname, as they do today.
        for h in ("hermes.pl4m.com", "my.pl4m.com", "a2a.pl4m.com", "voltus.pl4m.com"):
            self.cf.add_app(h.split(".")[0], h)

    def write_config(self, text):
        (self.tmp / "edge.yaml").write_text(textwrap.dedent(text))

    def runner(self, cmd, check):
        self.commands.append([str(c) for c in cmd])
        if cmd[0] == "openssl":
            return subprocess.run([str(c) for c in cmd], check=check, capture_output=True, text=True)
        return subprocess.CompletedProcess(cmd, 0, stdout="  --token-file value  ...", stderr="")

    def run_cli(self, *argv, expect=0):
        out, err = io.StringIO(), io.StringIO()
        env = {"HOME": str(self.tmp / "home"), "CLOUDFLARE_API_TOKEN": API_TOKEN,
               "CF_EDGE_CONFIG": str(self.tmp / "edge.yaml")}
        old_err, sys.stderr = sys.stderr, err
        try:
            code = cf.main(list(argv), transport=self.cf, runner=self.runner, env=env, out=out)
        finally:
            sys.stderr = old_err
        text = out.getvalue() + err.getvalue()
        self.assertNotIn(API_TOKEN, text, "API token leaked to output")
        for t in self.cf.tokens.values():
            self.assertNotIn(t, text, "tunnel token leaked to output")
        self.assertEqual(code, expect, text)
        return text

    def rule(self):
        return [r for r in (self.cf.ruleset or {}).get("rules", []) if r["description"] == "cf-edge-mtls"]


class TestYaml(unittest.TestCase):
    def test_example_parses(self):
        cfg = cf.load_config(HERE.parent / "edge.example.yaml")
        self.assertEqual(cfg["zone"], "pl4m.com")
        self.assertEqual([s["hostname"] for s in cfg["machines"]["studio"]["services"]],
                         ["hermes.pl4m.com", "my.pl4m.com", "a2a.pl4m.com"])
        self.assertEqual(cfg["machines"]["studio"]["services"][0]["origin"], "http://127.0.0.1:9120")
        self.assertIn("VOLTUS-MAC-MHG44PY22T", cfg["devices"])

    def test_block_and_flow_forms(self):
        doc = cf.parse_yaml(textwrap.dedent("""\
            a: 1            # comment
            b:
            - x
            - { k: "v # not a comment", n: [1, 2] }
            c:
              d: 'q'
              e:
                - f: g
                  h: http://127.0.0.1:1
            """))
        self.assertEqual(doc, {"a": 1, "b": ["x", {"k": "v # not a comment", "n": [1, 2]}],
                               "c": {"d": "q", "e": [{"f": "g", "h": "http://127.0.0.1:1"}]}})

    def test_rejects_bad_config(self):
        for bad, msg in [("auth: nope", "auth must be"), ("hostname: x.other.com", "not in zone")]:
            path = Path(tempfile.mkdtemp()) / "edge.yaml"
            field = bad.split(":")[0]
            svc = {"hostname": "a.pl4m.com", "origin": "http://127.0.0.1:1", "auth": "access"}
            svc[field] = bad.split(": ")[1]
            path.write_text(f"account_id: x\nzone: pl4m.com\nmachines:\n  m:\n    services:\n"
                            f"      - {{ hostname: {svc['hostname']}, origin: {svc['origin']}, auth: {svc['auth']} }}\n")
            with self.assertRaisesRegex(cf.CfEdgeError, msg):
                cf.load_config(path)


class TestApply(Case):
    def test_fresh_account_then_idempotent(self):
        self.run_cli("apply")
        names = {t["name"]: t for t in self.cf.tunnels}
        self.assertEqual(set(names), {"studio", "voltus"})
        studio = names["studio"]["id"]
        ingress = self.cf.configs[studio]["ingress"]
        self.assertEqual(ingress[-1], {"service": "http_status:404"})
        self.assertEqual(ingress[0], {"hostname": "hermes.pl4m.com", "service": "http://127.0.0.1:9120"})
        rec = {r["name"]: r for r in self.cf.dns}
        self.assertEqual(rec["a2a.pl4m.com"]["content"], f"{studio}.cfargotunnel.com")
        self.assertTrue(all(r["proxied"] and r["type"] == "CNAME" for r in rec.values()))
        self.assertEqual(sorted(self.cf.assoc), ["a2a.pl4m.com", "my.pl4m.com"])
        self.assertEqual(len(self.rule()), 1)

        n = len(self.cf.writes())
        out = self.run_cli("plan")
        self.assertIn("(none)", out)
        self.run_cli("apply")
        self.assertEqual(len(self.cf.writes()), n, "second apply should be a no-op")

    def test_dry_run_sends_no_writes_and_prints_requests(self):
        out = self.run_cli("apply", "--dry-run")
        self.assertEqual(self.cf.writes(), [])
        self.assertIn("POST https://api.cloudflare.com/client/v4/accounts/", out)
        self.assertIn('"config_src": "cloudflare"', out)
        self.assertIn("PUT https://api.cloudflare.com/client/v4/zones/", out)
        self.assertIn("http_status:404", out)

    def test_plan_is_read_only(self):
        self.run_cli("plan")
        self.assertEqual(self.cf.writes(), [])

    def test_paginates(self):
        for i in range(120):
            self.cf.add_dns("A", f"h{i}.pl4m.com", "192.0.2.1")
        self.cf.add_dns("A", "hermes.pl4m.com", "192.0.2.1")   # on page 3
        out = self.run_cli("plan", expect=1)
        self.assertIn("existing A record", out)

    # Invariant 1 ────────────────────────────────────────────────────────────
    def test_undeclared_resources_are_never_touched(self):
        other = self.cf.add_tunnel("lk-hermes")
        hosty = self.cf.add_tunnel("hosty")
        self.cf.configs[hosty["id"]] = {"ingress": [{"service": "http://127.0.0.1:1"}]}
        www = self.cf.add_dns("A", "pl4m.com", "192.0.2.10")
        h = self.cf.add_dns("CNAME", "hosty.pl4m.com", f"{hosty['id']}.cfargotunnel.com")
        self.cf.assoc = ["legacy.pl4m.com"]
        self.cf.ruleset = {"id": "rs1", "rules": [{"id": "r1", "description": "block bots",
                                                   "expression": "cf.client.bot", "action": "block"}]}
        app = self.cf.add_app("marketing", "pl4m.com")
        before = self.cf.snapshot()

        out = self.run_cli("plan")
        for s in ("tunnel lk-hermes", "tunnel hosty", "hosty.pl4m.com", "legacy.pl4m.com", "'block bots'"):
            self.assertIn(s, out)
        self.run_cli("apply")

        untouched = {other["id"], hosty["id"], www["id"], h["id"], "r1", app["id"]}
        for method, path, _, body in self.cf.writes():
            for uid in untouched:
                self.assertNotIn(uid, path + json.dumps(body), f"{method} {path} touched undeclared {uid}")
        after = self.cf.snapshot()
        self.assertEqual([t for t in after["tunnels"] if t["id"] in untouched],
                         [t for t in before["tunnels"] if t["id"] in untouched])
        self.assertEqual(after["configs"][hosty["id"]], before["configs"][hosty["id"]])
        for r in before["dns"]:
            self.assertIn(r, after["dns"])
        self.assertIn("legacy.pl4m.com", after["assoc"])
        self.assertIn(before["ruleset"]["rules"][0], after["ruleset"]["rules"])
        self.assertTrue(any(a["id"] == app["id"] for a in after["apps"]))

    def test_access_removal_only_for_single_domain_app(self):
        shared = self.cf.add_app("shared", "a2a.pl4m.com", "pl4m.com")
        self.run_cli("apply")
        self.assertIn(shared["id"], [a["id"] for a in self.cf.apps])

    # Invariant 2 ────────────────────────────────────────────────────────────
    def test_waf_expression_scoped_to_declared_cert_hosts(self):
        self.cf.assoc = ["legacy.pl4m.com"]
        self.run_cli("apply")
        expr = self.rule()[0]["expression"]
        self.assertEqual(expr, '(http.host in {"a2a.pl4m.com" "my.pl4m.com"} and '
                               '(not cf.tls_client_auth.cert_verified or cf.tls_client_auth.cert_revoked))')
        for h in ("legacy.pl4m.com", "hermes.pl4m.com", "voltus.pl4m.com", "\"pl4m.com\""):
            self.assertNotIn(h, expr)
        self.assertEqual(self.rule()[0]["action"], "block")

    def test_waf_rule_removed_when_no_cert_hosts(self):
        self.run_cli("apply")
        self.write_config(BASE.replace("cert+access", "access").replace("auth: cert ", "auth: access "))
        self.cf.add_app("a2a", "a2a.pl4m.com")
        self.run_cli("apply")
        self.assertEqual(self.rule(), [])
        self.assertEqual(self.cf.assoc, [])

    # Invariant 3 ────────────────────────────────────────────────────────────
    def test_cert_access_keeps_access_app_cert_removes_it(self):
        out = self.run_cli("apply")
        domains = {d for a in self.cf.apps for d in a["self_hosted_domains"]}
        self.assertIn("my.pl4m.com", domains)       # cert+access
        self.assertIn("hermes.pl4m.com", domains)   # access
        self.assertNotIn("a2a.pl4m.com", domains)   # cert
        self.assertIn("NO login", out)
        self.assertIn("a2a.pl4m.com is `auth: cert`", out)

    def test_access_removed_only_after_gate_is_in_place(self):
        self.run_cli("apply")
        order = [(m, p) for m, p, _, _ in self.cf.writes()]
        delete = next(i for i, (m, p) in enumerate(order) if "/access/apps/" in p)
        gate = [i for i, (m, p) in enumerate(order) if "hostname_associations" in p or "rulesets" in p]
        self.assertTrue(gate and max(gate) < delete)

    def test_missing_access_app_blocks_apply(self):
        self.cf.apps = [a for a in self.cf.apps if a["domain"] != "hermes.pl4m.com"]
        out = self.run_cli("apply", expect=1)
        self.assertIn("no Access application covers it", out)
        self.assertEqual(self.cf.writes(), [])

    # Invariant 5 ────────────────────────────────────────────────────────────
    def test_non_loopback_origins_warn(self):
        self.write_config(BASE.replace("http://127.0.0.1:8444", "http://0.0.0.0:8444")
                              .replace("http://127.0.0.1:8080", "http://192.168.1.5:8080"))
        out = self.run_cli("plan")
        self.assertIn("my.pl4m.com: origin http://0.0.0.0:8444 binds every interface", out)
        self.assertIn("voltus.pl4m.com: origin http://192.168.1.5:8080 is not loopback", out)
        self.assertNotIn("hermes.pl4m.com: origin", out)

    def test_locally_managed_tunnel_is_refused(self):
        self.cf.add_tunnel("studio", remote=False)
        out = self.run_cli("apply", expect=1)
        self.assertIn("locally managed", out)
        self.assertEqual(self.cf.writes(), [])


class TestMachineInstall(Case):
    def setUp(self):
        super().setUp()
        self.t = self.cf.add_tunnel("studio")

    def test_macos_install(self):
        self.run_cli("machine", "install", "studio", "--os", "macos")
        home = self.tmp / "home"
        tok = home / ".config/cf-edge/studio.token"
        self.assertEqual(tok.read_text(), self.cf.tokens[self.t["id"]])
        self.assertEqual(stat.S_IMODE(tok.stat().st_mode), 0o600)
        plist = home / "Library/LaunchAgents/ai.hermes.cloudflared.plist"
        doc = plistlib.loads(plist.read_bytes())
        self.assertEqual(doc["Label"], "ai.hermes.cloudflared")
        self.assertEqual(doc["ProgramArguments"][-2:], ["--token-file", str(tok)])
        secret = self.cf.tokens[self.t["id"]]
        self.assertNotIn(secret, plist.read_text())
        for c in self.commands:
            self.assertNotIn(secret, " ".join(c), "token must never be in argv")
        self.assertEqual(self.commands[-1][:2], ["launchctl", "bootstrap"])

    def test_linux_install(self):
        self.run_cli("machine", "install", "studio", "--os", "linux")
        unit = (self.tmp / "home/.config/systemd/user/cf-edge-cloudflared.service").read_text()
        self.assertIn("run --token-file", unit)
        self.assertNotIn(self.cf.tokens[self.t["id"]], unit)
        self.assertIn(["systemctl", "--user", "restart", "cf-edge-cloudflared.service"], self.commands)

    def test_dry_run_installs_nothing(self):
        out = self.run_cli("machine", "install", "studio", "--os", "macos", "--dry-run")
        self.assertIn(f"/cfd_tunnel/{self.t['id']}/token", out)
        self.assertIn("run: launchctl bootstrap", out)
        self.assertEqual(self.commands, [])
        self.assertFalse((self.tmp / "home").exists())
        self.assertFalse(any("/token" in p for _, p, _, _ in self.cf.log))


@unittest.skipUnless(HAS_OPENSSL, "needs openssl")
class TestDevices(Case):
    # Invariant 4 ────────────────────────────────────────────────────────────
    def test_enroll_sends_only_csr(self):
        out = self.run_cli("device", "enroll", "tyler-iphone")
        d = self.tmp / "home/.config/cf-edge/devices/tyler-iphone"
        key = (d / "key.pem").read_text()
        self.assertIn("PRIVATE KEY", key)
        self.assertEqual(stat.S_IMODE((d / "key.pem").stat().st_mode), 0o600)
        posts = [b for m, p, _, b in self.cf.writes() if p.endswith("/client_certificates")]
        self.assertEqual(len(posts), 1)
        self.assertEqual(set(posts[0]), {"csr", "validity_days"})
        self.assertIn("CERTIFICATE REQUEST", posts[0]["csr"])
        for _, _, _, body in self.cf.log:
            blob = json.dumps(body)
            self.assertNotIn("PRIVATE KEY", blob)
            self.assertNotIn(key.splitlines()[1], blob)
        self.assertIn("login.keychain-db", out)
        self.assertNotIn("Local Items", out.replace('not "Local Items"', ""))
        self.assertEqual(self.cf.certs[0]["common_name"], "tyler-iphone")

    def test_p12_is_legacy_3des_and_mobileconfig_wraps_it(self):
        self.run_cli("device", "enroll", "tyler-iphone")
        d = self.tmp / "home/.config/cf-edge/devices/tyler-iphone"
        info = subprocess.run(["openssl", "pkcs12", "-info", "-noout", "-in", d / "tyler-iphone.p12",
                               "-passin", f"file:{d / 'p12.pass'}"], capture_output=True, text=True, check=True)
        self.assertIn("MAC: sha1", info.stderr + info.stdout)
        self.assertIn("pbeWithSHA1And3-KeyTripleDES-CBC", info.stderr + info.stdout)
        self.assertNotIn("PBES2", info.stderr + info.stdout)
        profile = plistlib.loads((d / "tyler-iphone.mobileconfig").read_bytes())
        payload = profile["PayloadContent"][0]
        self.assertEqual(payload["PayloadType"], "com.apple.security.pkcs12")
        self.assertEqual(payload["PayloadContent"], (d / "tyler-iphone.p12").read_bytes())
        self.assertNotIn("Password", payload)

    def test_enroll_requires_declared_device(self):
        out = self.run_cli("device", "enroll", "stranger", expect=1)
        self.assertIn("not listed", out)

    def test_enroll_dry_run_sends_nothing(self):
        out = self.run_cli("device", "enroll", "trl-fedora", "--dry-run")
        self.assertEqual(self.cf.writes(), [])
        self.assertIn("BEGIN CERTIFICATE REQUEST", out)
        self.assertNotIn("PRIVATE KEY", out)

    def test_revoke(self):
        self.run_cli("device", "enroll", "trl-fedora")
        cid = self.cf.certs[0]["id"]
        self.run_cli("device", "revoke", "trl-fedora", "--dry-run")
        self.assertEqual(self.cf.certs[0]["status"], "active")
        self.run_cli("device", "revoke", "trl-fedora")
        self.assertEqual(self.cf.certs[0]["status"], "revoked")
        self.assertIn(("DELETE", f"/zones/{ZONE_ID}/client_certificates/{cid}"),
                      [(m, p) for m, p, _, _ in self.cf.log])
        self.assertFalse((self.tmp / "home/.config/cf-edge/devices/trl-fedora").exists())


class TestToken(unittest.TestCase):
    def test_reads_toolbelt_secrets_file(self):
        tmp = Path(tempfile.mkdtemp())
        f = tmp / "secrets.env"
        f.write_text("OTHER='x'\nCLOUDFLARE_API_TOKEN='abc'\\''def'\n")
        self.assertEqual(cf.load_token({"TOOLBELT_SECRETS_ENV": str(f)}), "abc'def")
        self.assertEqual(cf.load_token({"CLOUDFLARE_API_TOKEN": "env"}), "env")
        with self.assertRaisesRegex(cf.CfEdgeError, "store-secret"):
            cf.load_token({"HOME": str(tmp)})


if __name__ == "__main__":
    unittest.main()
