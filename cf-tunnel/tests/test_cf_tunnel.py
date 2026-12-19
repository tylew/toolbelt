"""Offline tests for cf-tunnel. HTTP and ssh are faked; nothing touches the network.

    python3 -m unittest discover -s cf-tunnel/tests -v
"""
import copy
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import re
import secrets
import tempfile
import unittest
import urllib.parse
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "cf-tunnel"
_loader = importlib.machinery.SourceFileLoader("cf_tunnel", str(SCRIPT))
_spec = importlib.util.spec_from_loader("cf_tunnel", _loader)
cft = importlib.util.module_from_spec(_spec)
_loader.exec_module(cft)

ACCOUNT = "acct0"
ZONE_ID = "zone0"


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


class FakeCloudflare:
    """In-memory Cloudflare API, enough for cf-tunnel. Records every write."""

    def __init__(self):
        self.api_token = "cfapi-" + secrets.token_urlsafe(24)  # generated, never a fixture
        self.tunnels = {}   # id -> tunnel
        self.tokens = {}    # id -> tunnel token
        self.configs = {}   # id -> config dict
        self.conns = {}     # id -> list of connectors
        self.dns = {}       # id -> record
        self.apps = {}      # id -> access app
        self.writes = []    # (method, path, body)
        self.seq = 0

    def nid(self, p):
        self.seq += 1
        return f"{p}{self.seq:04d}"

    # seeding helpers
    def add_tunnel(self, name, src="cloudflare", ingress=None, connected=False):
        tid = self.nid("tun")
        self.tunnels[tid] = {"id": tid, "name": name, "config_src": src, "status": "inactive"}
        self.tokens[tid] = "tt-" + secrets.token_urlsafe(32)
        self.configs[tid] = {"ingress": ingress or [{"service": "http_status:404"}]}
        self.conns[tid] = [{"id": "c1", "conns": [{"colo_name": "sjc"}]}] if connected else []
        return tid

    def add_dns(self, type_, name, content, proxied=True):
        rid = self.nid("rec")
        self.dns[rid] = {"id": rid, "type": type_, "name": name, "content": content, "proxied": proxied}
        return rid

    def add_app(self, domain, policies=None, **extra):
        aid = self.nid("app")
        app = {"id": aid, "name": domain, "domain": domain, "type": "self_hosted",
               "policies": policies if policies is not None else [], **extra}
        self.apps[aid] = app
        return aid

    def connect(self, tid):
        self.conns[tid] = [{"id": "c-new", "conns": [{"colo_name": "sjc"}]}]

    # transport
    def __call__(self, method, url, headers, body):
        assert headers["Authorization"] == f"Bearer {self.api_token}"
        u = urllib.parse.urlparse(url)
        path, q = u.path.removeprefix("/client/v4"), dict(urllib.parse.parse_qsl(u.query))
        data = json.loads(body) if body else None
        if method != "GET":
            self.writes.append((method, path, copy.deepcopy(data)))
        res = self.route(method, path, q, data)
        if isinstance(res, tuple):
            return res[0], json.dumps({"success": False, "errors": [{"code": 0, "message": res[1]}]}).encode()
        return 200, json.dumps({"success": True, "result": res}).encode()

    def page(self, items, q):
        n, size = int(q.get("page", 1)), int(q.get("per_page", 100))
        return items[(n - 1) * size: n * size]

    def route(self, method, path, q, data):
        a = f"/accounts/{ACCOUNT}"
        m = re.fullmatch(a + r"/cfd_tunnel/([^/]+)(/.*)?", path)
        if path == a + "/cfd_tunnel":
            if method == "GET":
                ts = [dict(t, connections=self.conns[t["id"]]) for t in self.tunnels.values()]
                if "name" in q:
                    ts = [t for t in ts if t["name"] == q["name"]]
                return self.page(ts, q)
            tid = self.add_tunnel(data["name"], data.get("config_src", "local"))
            return self.tunnels[tid]
        if m:
            tid, rest = m.group(1), m.group(2) or ""
            if tid not in self.tunnels:
                return 404, "no tunnel"
            if rest == "/token":
                return self.tokens[tid]
            if rest == "/connections":
                if method == "DELETE":
                    self.conns[tid] = []
                return self.conns[tid]
            if rest == "/configurations":
                if method == "PUT":
                    self.configs[tid] = data["config"]
                return {"tunnel_id": tid, "config": self.configs[tid]}
            if rest == "" and method == "DELETE":
                return self.tunnels.pop(tid)
        if path == "/zones":
            return [{"id": ZONE_ID, "name": q["name"]}] if q.get("name") == "pl4m.com" else []
        if path == f"/zones/{ZONE_ID}/dns_records":
            if method == "GET":
                recs = list(self.dns.values())
                if "name" in q:
                    recs = [r for r in recs if r["name"] == q["name"]]
                if "type" in q:
                    recs = [r for r in recs if r["type"] == q["type"]]
                return self.page(recs, q)
            rid = self.add_dns(data["type"], data["name"], data["content"], data.get("proxied", False))
            return self.dns[rid]
        m = re.fullmatch(f"/zones/{ZONE_ID}/dns_records/([^/]+)", path)
        if m:
            rid = m.group(1)
            if method == "DELETE":
                return {"id": self.dns.pop(rid)["id"]}
            self.dns[rid].update(data)
            return self.dns[rid]
        if path == a + "/access/apps":
            if method == "GET":
                return self.page(list(self.apps.values()), q)
            aid = self.add_app(data["domain"], data.get("policies"))
            return self.apps[aid]
        m = re.fullmatch(a + r"/access/apps/([^/]+)(/policies)?", path)
        if m:
            app = self.apps[m.group(1)]
            if method == "DELETE":
                return {"id": self.apps.pop(app["id"])["id"]}
            return app["policies"] if m.group(2) else app
        return 404, f"unhandled {method} {path}"


OAUTH_401 = ("HTTP/2 401\r\nwww-authenticate: Cloudflare-Access resource_metadata="
             "\"https://{host}/.well-known/cloudflare-access-protected-resource/\"\r\n"
             "content-type: application/json\r\n\r\n")


class Result:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class FakeMachine:
    """Pretends to be ssh/sh on one machine (+ curl on the hub)."""

    def __init__(self, cf, os_="Darwin", cloudflared="/opt/homebrew/bin/cloudflared", user="tyler"):
        self.cf = cf
        self.os, self.user = os_, user
        self.home = f"/Users/{user}" if os_ == "Darwin" else f"/home/{user}"
        self.cloudflared = cloudflared
        self.token_sha = self.service_sha = None
        self.loaded = False
        self.legacy = False
        self.foreign = []
        self.calls = []        # (argv, stdin, env)
        self.scripts = []      # (kind, stdin) for every non-probe script run
        self.curl = "HTTP/2 302\r\nlocation: https://team.cloudflareaccess.com/cdn-cgi/access/login\r\n\r\n"
        self.connect_tunnel = None
        self.access_oauth = None  # None | "by-accept" | "always-401"
        # DNS as seen from the hub: what 1.1.1.1 answers (None = NXDOMAIN), whether
        # the local resolver has the name negative-cached, and which tools exist.
        self.public_ip = "104.16.1.1"
        self.local_nxdomain = False
        self.doh_ok = True
        self.has_dig = True

    def __call__(self, argv, stdin, env):
        self.calls.append((list(argv), stdin, dict(env)))
        if argv[0] == "curl" and any("dns-query" in a for a in argv):
            if not self.doh_ok:
                return Result(7)
            if self.public_ip is None:
                return Result(0, json.dumps({"Status": 3}))
            return Result(0, json.dumps({"Status": 0, "Answer": [
                {"name": "x", "type": 5, "data": "tun.cfargotunnel.com."},
                {"name": "x", "type": 1, "data": self.public_ip}]}))
        if argv[0] == "dig":
            if not self.has_dig:
                raise FileNotFoundError("dig")
            return Result(0, f"{self.public_ip}\n" if self.public_ip else "")
        if argv[0] == "curl" and self.access_oauth:
            # Managed OAuth: browsers get the login redirect, other clients a 401 challenge.
            if "Accept: text/html" in argv and self.access_oauth != "always-401":
                return Result(0, self.curl)
            return Result(0, OAUTH_401.format(host=argv[-1].removeprefix("https://")))
        if argv[0] == "curl":
            pinned = "--resolve" in argv
            if not pinned and self.local_nxdomain:
                return Result(6, "", "curl: (6) Could not resolve host")
            if not pinned and self.public_ip is None:
                return Result(6, "", "curl: (6) Could not resolve host")
            return Result(0, self.curl)
        script = argv[-1]
        if 'echo "os=$(uname -s)"' in script:
            return Result(0, self.probe())
        kind = self.kind(script)
        self.scripts.append((kind, stdin))
        if kind == "write-token":
            self.token_sha = sha(stdin)
        elif kind in ("install-macos", "install-linux"):
            self.service_sha, self.loaded = sha(stdin), True
            if self.connect_tunnel:
                self.cf.connect(self.connect_tunnel())
        elif kind == "install-cloudflared":
            self.cloudflared = "/opt/homebrew/bin/cloudflared" if self.os == "Darwin" else "/usr/bin/cloudflared"
        elif kind.startswith("uninstall"):
            self.service_sha = self.token_sha = None
            self.loaded = False
        return Result(0)

    @staticmethod
    def kind(script):
        if "token.new" in script:
            return "write-token"
        if "launchctl bootstrap" in script:
            return "install-macos"
        if "systemctl restart" in script:
            return "install-linux"
        if "install cloudflared" in script or "cloudflared-linux-" in script:
            return "install-cloudflared"
        if "launchctl bootout" in script:
            return "uninstall-macos"
        if "disable --now" in script:
            return "uninstall-linux"
        return "unknown"

    def probe(self):
        lines = [f"os={self.os}", "arch=arm64", f"user={self.user}", "uid=501", f"home={self.home}",
                 f"cloudflared={self.cloudflared or ''}"]
        if self.cloudflared:
            lines.append("token_file_flag=yes")
        if self.token_sha:
            lines.append(f"token_sha={self.token_sha}")
        if self.service_sha:
            lines.append(f"service_sha={self.service_sha}")
        if self.loaded:
            lines.append("service_loaded=yes")
        if self.legacy:
            lines.append("legacy_daemon=yes")
        lines += [f"foreign={f}" for f in self.foreign]
        return "\n".join(lines) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.cf = FakeCloudflare()
        self.m = FakeMachine(self.cf)
        self.m.connect_tunnel = lambda: self.tid("studio") or self.tid("trl-fedora")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"CLOUDFLARE_API_TOKEN": self.cf.api_token, "CF_ACCOUNT_ID": ACCOUNT, "CF_ZONE": "pl4m.com",
                    "PATH": "/usr/bin:/bin", "HOME": self.tmp.name,
                    "TOOLBELT_SECRETS_ENV": str(Path(self.tmp.name) / "none.env")}
        self.sleeps = 0

    def tid(self, name):
        for t in self.cf.tunnels.values():
            if t["name"] == name:
                return t["id"]
        return None

    def run_cli(self, *argv):
        self.out, self.err = io.StringIO(), io.StringIO()

        def sleep(_):
            self.sleeps += 1

        self.rc = cft.main(list(argv), env=self.env, transport=self.cf, runner=self.m, sleep=sleep,
                           out=self.out, err=self.err)
        return self.rc

    @property
    def output(self):
        return self.out.getvalue() + self.err.getvalue()

    def mutating_scripts(self):
        return [k for k, _ in self.m.scripts]


# ── add ──────────────────────────────────────────────────────────────────────


class AddTests(Base):
    def test_add_creates_remote_tunnel_and_installs_launchagent(self):
        self.assertEqual(self.run_cli("add", "studio", "--local"), 0, self.output)
        tid = self.tid("studio")
        self.assertEqual(self.cf.tunnels[tid]["config_src"], "cloudflare")
        self.assertEqual(self.mutating_scripts(), ["write-token", "install-macos"])
        plist = self.m.scripts[1][1]
        self.assertIn("<string>ai.hermes.cloudflared</string>", plist)
        self.assertIn("<string>--token-file</string>", plist)
        self.assertIn("/Users/tyler/.config/cloudflared-hermes/token", plist)
        self.assertEqual(self.m.calls[0][0][:2], ["sh", "-c"])  # --local: no ssh
        self.assertIn("connected", self.output)

    def test_add_over_ssh_on_linux_installs_cloudflared_and_systemd_unit(self):
        self.m = FakeMachine(self.cf, os_="Linux", cloudflared=None, user="tyler")
        self.m.connect_tunnel = lambda: self.tid("trl-fedora")
        self.assertEqual(self.run_cli("add", "trl-fedora"), 0, self.output)
        self.assertEqual(self.mutating_scripts(), ["install-cloudflared", "write-token", "install-linux"])
        argv = self.m.calls[0][0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("trl-fedora", argv)  # --ssh defaults to the machine name
        unit = self.m.scripts[2][1]
        self.assertIn("User=tyler", unit)
        self.assertIn("ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate run --token-file "
                      "/home/tyler/.config/cloudflared-hermes/token", unit)

    def test_add_fails_if_tunnel_never_connects(self):
        self.m.connect_tunnel = None
        self.assertEqual(self.run_cli("add", "studio", "--local"), 1)
        self.assertIn("no active connections", self.output)

    def test_add_refuses_locally_managed_tunnel(self):
        self.cf.add_tunnel("studio", src="local")
        self.assertEqual(self.run_cli("add", "studio", "--local"), 1)
        self.assertIn("cf-tunnel migrate studio", self.output)
        self.assertEqual(self.mutating_scripts(), [])

    # Invariant 4: idempotent.
    def test_invariant4_add_twice_one_tunnel_one_service(self):
        self.assertEqual(self.run_cli("add", "studio", "--local"), 0, self.output)
        first = list(self.m.scripts)
        self.assertEqual(self.run_cli("add", "studio", "--local"), 0, self.output)
        creates = [w for w in self.cf.writes if w[0] == "POST" and w[1].endswith("/cfd_tunnel")]
        self.assertEqual(len(creates), 1)
        self.assertEqual(len([t for t in self.cf.tunnels.values() if t["name"] == "studio"]), 1)
        self.assertEqual(self.m.scripts, first, "second add must not reinstall anything")
        self.assertIn("already installed and running", self.output)

    def test_invariant4_add_reuses_existing_tunnel(self):
        tid = self.cf.add_tunnel("studio")
        self.assertEqual(self.run_cli("add", "studio", "--local"), 0, self.output)
        self.assertEqual([w for w in self.cf.writes if w[0] == "POST"], [])
        self.assertEqual(list(self.cf.tunnels), [tid])

    # Invariant 5: never two cloudflared services for one tunnel.
    def test_invariant5_legacy_launchdaemon_refused_not_removed(self):
        self.m.legacy = True
        self.assertEqual(self.run_cli("add", "studio", "--local"), 1)
        self.assertIn("sudo cloudflared service uninstall", self.output)
        self.assertIn(cft.LEGACY_DAEMON, self.output)
        self.assertEqual(self.mutating_scripts(), [], "must not install, or remove the daemon")
        self.assertEqual(self.cf.writes, [])
        for argv, _, _ in self.m.calls:
            self.assertNotRegex(argv[-1], r"rm[^\n]*com\.cloudflare\.cloudflared")

    def test_invariant5_other_cloudflared_service_refused(self):
        self.m = FakeMachine(self.cf, os_="Linux")
        self.m.foreign = ["/etc/systemd/system/cloudflared.service"]
        self.assertEqual(self.run_cli("add", "trl-fedora"), 1)
        self.assertIn("systemctl disable --now cloudflared.service", self.output)
        self.assertEqual(self.mutating_scripts(), [])

    def test_invariant5_reinstall_replaces_our_service_in_place(self):
        self.assertEqual(self.run_cli("add", "studio", "--local"), 0, self.output)
        self.m.cloudflared = "/usr/local/bin/cloudflared"  # rendered plist changes
        self.assertEqual(self.run_cli("add", "studio", "--local"), 0, self.output)
        self.assertEqual(self.mutating_scripts(), ["write-token", "install-macos", "install-macos"])
        script = next(a[-1] for a, _, _ in self.m.calls if "launchctl bootstrap" in a[-1])
        self.assertLess(script.index("launchctl bootout"), script.index("launchctl bootstrap"))
        self.assertIn("systemctl restart", cft.INSTALL_LINUX)
        self.assertNotIn("systemctl start ", cft.INSTALL_LINUX)

    def test_add_dry_run_writes_nothing(self):
        self.assertEqual(self.run_cli("add", "studio", "--local", "--dry-run"), 0, self.output)
        self.assertEqual(self.cf.writes, [])
        self.assertEqual(self.mutating_scripts(), [])
        self.assertIn("[dry-run] would create", self.output)
        tid = self.cf.add_tunnel("studio")
        self.assertEqual(self.run_cli("add", "studio", "--local", "--dry-run"), 0, self.output)
        self.assertEqual(self.cf.writes, [])
        self.assertEqual(self.mutating_scripts(), [])
        self.assertEqual(self.cf.conns[tid], [])


# ── Invariant 3: tokens ──────────────────────────────────────────────────────


class TokenTests(Base):
    def assert_never_leaks(self, token):
        self.assertNotIn(token, self.output)
        for argv, _, env in self.m.calls:
            self.assertFalse(any(token in a for a in argv), f"token in argv: {argv[:3]}")
            self.assertNotIn(token, env.values())

    def test_invariant3_tunnel_token_only_via_stdin(self):
        self.m = FakeMachine(self.cf, os_="Linux")
        self.m.connect_tunnel = lambda: self.tid("trl-fedora")
        self.assertEqual(self.run_cli("add", "trl-fedora", "--ssh", "trl-fedora"), 0, self.output)
        token = self.cf.tokens[self.tid("trl-fedora")]
        self.assert_never_leaks(token)
        carriers = [kind for kind, stdin in self.m.scripts if stdin and token in stdin]
        self.assertEqual(carriers, ["write-token"])
        self.assertNotIn(token, self.m.scripts[-1][1])  # not baked into the unit

    def test_invariant3_api_token_never_shipped(self):
        self.m = FakeMachine(self.cf, os_="Linux")
        self.m.connect_tunnel = lambda: self.tid("trl-fedora")
        self.env["CF_API_TOKEN"] = self.cf.api_token
        self.env["SOME_ALIAS"] = self.cf.api_token
        self.assertEqual(self.run_cli("add", "trl-fedora"), 0, self.output)
        self.cf.add_app("my.pl4m.com", [{"id": "p1", "reusable": True, "precedence": 1}])
        self.assertEqual(self.run_cli("route", "trl-fedora", "x.pl4m.com", "8080"), 0, self.output)
        self.assertTrue(self.m.calls)
        for argv, stdin, env in self.m.calls:
            self.assertFalse(any(self.cf.api_token in a for a in argv))
            self.assertNotIn(self.cf.api_token, stdin or "")
            self.assertNotIn(self.cf.api_token, env.values())
            self.assertNotIn("CLOUDFLARE_API_TOKEN", env)
        self.assertNotIn(self.cf.api_token, self.output)

    def test_invariant3_redacts_token_if_an_error_echoes_it(self):
        token_holder = {}

        def failing(argv, stdin, env):
            if stdin and "tt-" in stdin:
                token_holder["t"] = stdin
                return Result(1, "", f"boom: {stdin}")
            return FakeMachine.__call__(self.m, argv, stdin, env)

        runner = failing
        self.out, self.err = io.StringIO(), io.StringIO()
        rc = cft.main(["add", "studio", "--local"], env=self.env, transport=self.cf, runner=runner,
                      sleep=lambda _: None, out=self.out, err=self.err)
        self.assertEqual(rc, 1)
        self.assertNotIn(token_holder["t"], self.output)
        self.assertIn("[REDACTED]", self.output)

    def test_templates_carry_no_token(self):
        for f in (cft.TEMPLATES).iterdir():
            text = f.read_text()
            self.assertIn("--token-file", text)
            self.assertNotRegex(text, r"--token(\s|</string>\s*<string>)(?!-file)")


# ── route / unroute: invariants 1 and 2 ──────────────────────────────────────


class RouteBase(Base):
    def setUp(self):
        super().setUp()
        self.tun = self.cf.add_tunnel("studio", ingress=[
            {"hostname": "old.pl4m.com", "service": "http://127.0.0.1:3000"},
            {"service": "http_status:404"}])
        self.other = self.cf.add_tunnel("voltus", ingress=[
            {"hostname": "hosty.pl4m.com", "service": "http://127.0.0.1:9000"}, {"service": "http_status:404"}])
        # The zone also serves the marketing site and hosty: route must not touch these.
        self.cf.add_dns("A", "pl4m.com", "192.0.2.10")
        self.cf.add_dns("CNAME", "www.pl4m.com", "pl4m-site.pages.dev")
        self.cf.add_dns("CNAME", "hosty.pl4m.com", f"{self.other}.cfargotunnel.com")
        self.cf.add_dns("CNAME", "old.pl4m.com", f"{self.tun}.cfargotunnel.com")
        self.ref = self.cf.add_app("my.pl4m.com", [
            {"id": "pol-reusable", "reusable": True, "precedence": 2, "name": "team"},
            {"id": "pol-legacy", "precedence": 1, "name": "me", "decision": "allow",
             "include": [{"email": {"email": "me@example.com"}}], "exclude": [], "require": []}],
            session_duration="24h")
        self.cf.add_app("hosty.pl4m.com", [{"id": "pol-x", "reusable": True}])
        self.cf.writes.clear()
        self.before_dns = copy.deepcopy(self.cf.dns)
        self.before_apps = copy.deepcopy(self.cf.apps)
        self.before_other_cfg = copy.deepcopy(self.cf.configs[self.other])

    def assert_untouched_except(self, host):
        for rid, rec in self.before_dns.items():
            if rec["name"] != host:
                self.assertEqual(self.cf.dns.get(rid), rec, f"{rec['name']} was modified")
        for aid, app in self.before_apps.items():
            if app["domain"] != host:
                self.assertEqual(self.cf.apps.get(aid), app, f"Access app {app['domain']} was modified")
        self.assertEqual(self.cf.configs[self.other], self.before_other_cfg)
        for method, path, body in self.cf.writes:
            if "/dns_records" in path:
                rid = path.rsplit("/", 1)[-1]
                name = (body or {}).get("name") or self.before_dns.get(rid, {}).get("name") or \
                    self.cf.dns.get(rid, {}).get("name")
                self.assertEqual(name, host, f"{method} {path}")
            if "/access/apps" in path:
                aid = path.rsplit("/", 1)[-1]
                dom = (body or {}).get("domain") or self.before_apps.get(aid, {}).get("domain")
                self.assertEqual(dom, host, f"{method} {path}")
            if "/cfd_tunnel/" in path:
                self.assertIn(self.tun, path)

    def records(self, name):
        return [r for r in self.cf.dns.values() if r["name"] == name]

class RouteTests(RouteBase):
    def test_route_happy_path(self):
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        ingress = self.cf.configs[self.tun]["ingress"]
        self.assertEqual(ingress, [{"hostname": "old.pl4m.com", "service": "http://127.0.0.1:3000"},
                                   {"hostname": "api.pl4m.com", "service": "http://127.0.0.1:8080"},
                                   {"service": "http_status:404"}])
        [rec] = self.records("api.pl4m.com")
        self.assertEqual((rec["type"], rec["content"], rec["proxied"]),
                         ("CNAME", f"{self.tun}.cfargotunnel.com", True))
        [app] = [a for a in self.cf.apps.values() if a["domain"] == "api.pl4m.com"]
        self.assertEqual(app["policies"][0]["name"], "me")
        self.assertEqual(app["policies"][1], {"id": "pol-reusable", "precedence": 2})
        curl = [a for a, _, _ in self.m.calls if a[0] == "curl" and "-sI" in a]
        self.assertEqual(curl, [["curl", "-sI", "--max-time", "10", "-H", "Accept: text/html", "--resolve", "api.pl4m.com:443:104.16.1.1",
                                 "https://api.pl4m.com"]])
        self.assert_untouched_except("api.pl4m.com")

    def test_route_is_idempotent(self):
        self.run_cli("route", "studio", "api.pl4m.com", "8080")
        self.cf.writes.clear()
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(self.cf.writes, [])

    def test_route_warns_on_non_loopback_origin(self):
        self.assertEqual(self.run_cli("route", "studio", "nas.pl4m.com", "http://192.168.1.5:5000"), 0)
        self.assertIn("not loopback", self.err.getvalue())

    def test_route_adds_catch_all_if_missing(self):
        self.cf.configs[self.tun] = {"ingress": [], "originRequest": {"noTLSVerify": False}}
        self.run_cli("route", "studio", "api.pl4m.com", "8080")
        cfg = self.cf.configs[self.tun]
        self.assertEqual(cfg["ingress"][-1], {"service": "http_status:404"})
        self.assertEqual(cfg["originRequest"], {"noTLSVerify": False})  # other config preserved

    # Invariant 1
    def test_invariant1_route_touches_only_the_named_hostname(self):
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assert_untouched_except("api.pl4m.com")

    def test_invariant1_route_refuses_to_overwrite_non_tunnel_record(self):
        for host in ("www.pl4m.com", "pl4m.com"):
            self.assertEqual(self.run_cli("route", "studio", host, "8080"), 1)
            self.assertIn("refusing to overwrite", self.output)
        self.assertEqual(self.cf.writes, [])

    def test_invariant1_route_wont_steal_another_tunnels_hostname(self):
        self.assertEqual(self.run_cli("route", "studio", "hosty.pl4m.com", "8080"), 1)
        self.assertIn("--replace", self.output)
        self.assertEqual(self.cf.writes, [])

    def test_route_outside_zone_refused(self):
        self.assertEqual(self.run_cli("route", "studio", "evil.example.com", "8080"), 1)
        self.assertEqual(self.cf.writes, [])

    def test_invariant1_unroute_touches_only_the_named_hostname(self):
        self.cf.add_app("old.pl4m.com", [{"id": "p", "reusable": True}])
        self.before_apps = copy.deepcopy(self.cf.apps)
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com", "--delete-access"), 0, self.output)
        self.assertEqual(self.records("old.pl4m.com"), [])
        self.assertEqual(self.cf.configs[self.tun]["ingress"], [{"service": "http_status:404"}])
        self.assertFalse([a for a in self.cf.apps.values() if a["domain"] == "old.pl4m.com"])
        self.assert_untouched_except("old.pl4m.com")

    def test_invariant1_unroute_leaves_records_that_are_not_this_tunnels(self):
        self.assertEqual(self.run_cli("unroute", "studio", "hosty.pl4m.com", "--delete-access"), 0)
        self.assertEqual(self.cf.dns, self.before_dns)
        self.assertIn("not this tunnel's", self.err.getvalue())
        self.assertEqual(self.run_cli("unroute", "studio", "www.pl4m.com"), 0)
        self.assertEqual(self.cf.dns, self.before_dns)

    def test_invariant1_unroute_keeps_shared_access_app(self):
        aid = self.cf.add_app("old.pl4m.com", [], self_hosted_domains=["old.pl4m.com", "other.pl4m.com"])
        self.run_cli("unroute", "studio", "old.pl4m.com", "--delete-access")
        self.assertIn(aid, self.cf.apps)

    def test_unroute_keeps_access_app_by_default(self):
        aid = self.cf.add_app("old.pl4m.com", [{"id": "p", "reusable": True}])
        self.run_cli("unroute", "studio", "old.pl4m.com")
        self.assertIn(aid, self.cf.apps)

    # Invariant 2
    def test_invariant2_access_app_exists_before_dns(self):
        self.run_cli("route", "studio", "api.pl4m.com", "8080")
        kinds = [("access" if "/access/apps" in p else "dns" if "/dns_records" in p else "tunnel")
                 for _, p, _ in self.cf.writes]
        self.assertLess(kinds.index("access"), kinds.index("dns"))

    def test_invariant2_no_reference_app_means_no_writes(self):
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080", "--access-like", "nope.pl4m.com"), 1)
        self.assertIn("unprotected", self.output)
        self.assertEqual(self.cf.writes, [])

    def test_invariant2_reference_app_without_policies_refused(self):
        self.cf.add_app("open.pl4m.com", [])
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080", "--access-like", "open.pl4m.com"), 1)
        self.assertEqual(self.cf.writes, [])

    def test_invariant2_existing_wildcard_app_is_reused(self):
        self.cf.add_app("*.pl4m.com", [{"id": "p", "reusable": True}])
        self.run_cli("route", "studio", "api.pl4m.com", "8080")
        self.assertFalse([w for w in self.cf.writes if "/access/apps" in w[1]])

    def test_invariant2_publicly_reachable_hostname_is_rolled_back(self):
        self.m.curl = "HTTP/2 200\r\ncontent-type: text/html\r\n\r\n"
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1)
        self.assertEqual(self.records("api.pl4m.com"), [], "public hostname must not stay in DNS")
        self.assertIn("did not redirect to Access", self.output)
        self.assertEqual(self.sleeps, cft.Ctx(self.env, None, None, None, None).tries - 1)

    def test_invariant2_redirect_elsewhere_is_not_access(self):
        self.m.curl = "HTTP/2 302\r\nlocation: https://evil.example.com/cloudflareaccess.com\r\n\r\n"
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1)
        self.assertEqual(self.records("api.pl4m.com"), [])

    def test_invariant2_replace_rolls_back_to_previous_tunnel(self):
        self.m.curl = ""
        self.assertEqual(self.run_cli("route", "studio", "hosty.pl4m.com", "8080", "--replace"), 1)
        [rec] = self.records("hosty.pl4m.com")
        self.assertEqual(rec["content"], f"{self.other}.cfargotunnel.com")

    def test_route_dry_run_writes_nothing(self):
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080", "--dry-run"), 0, self.output)
        self.assertEqual(self.cf.writes, [])
        self.assertFalse([a for a, _, _ in self.m.calls if a[0] == "curl"])
        self.assertEqual(self.output.count("[dry-run]"), 4)

    def test_unroute_dry_run_writes_nothing(self):
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com", "--delete-access", "--dry-run"), 0)
        self.assertEqual(self.cf.writes, [])


class ReviewFixTests(RouteBase):
    """Findings from the PR #7 review."""

    # (1) --delete-access must not strip Access off a name that still resolves.
    def test_delete_access_kept_while_other_tunnel_record_remains(self):
        aid = next(a for a, app in self.cf.apps.items() if app["domain"] == "hosty.pl4m.com")
        self.assertEqual(self.run_cli("unroute", "studio", "hosty.pl4m.com", "--delete-access"), 0, self.output)
        self.assertIn(aid, self.cf.apps)
        self.assertIn("would leave it public", self.err.getvalue())

    def test_delete_access_kept_while_non_tunnel_record_remains(self):
        aid = self.cf.add_app("www.pl4m.com", [{"id": "p", "reusable": True}])
        self.assertEqual(self.run_cli("unroute", "studio", "www.pl4m.com", "--delete-access"), 0, self.output)
        self.assertIn(aid, self.cf.apps)

    def test_delete_access_kept_if_dns_delete_did_not_take(self):
        aid = self.cf.add_app("old.pl4m.com", [{"id": "p", "reusable": True}])
        real = self.cf.route

        def sticky(method, path, q, data):  # the API "succeeds" but the record survives
            if method == "DELETE" and "/dns_records/" in path:
                return {"id": path.rsplit("/", 1)[-1]}
            return real(method, path, q, data)

        self.cf.route = sticky
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com", "--delete-access"), 0, self.output)
        self.assertIn(aid, self.cf.apps)

    def test_delete_access_still_works_once_dns_is_gone(self):
        aid = self.cf.add_app("old.pl4m.com", [{"id": "p", "reusable": True}])
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com", "--delete-access"), 0, self.output)
        self.assertNotIn(aid, self.cf.apps)

    # (2) names that ssh would parse as options.
    def test_option_like_machine_name_rejected_before_ssh(self):
        for argv in (["add", "--", "-oProxyCommand=touch /tmp/pwned"],
                     ["add", "studio", "--ssh=-oProxyCommand=touch /tmp/pwned"],
                     ["rm", "studio", "--ssh=-oProxyCommand=x"],
                     ["add", "bad name"], ["add", "a;b"], ["migrate", "studio", "--from=-x"]):
            self.m.calls.clear()
            self.assertEqual(self.run_cli(*argv), 1, argv)
            self.assertIn("invalid", self.err.getvalue())
            self.assertEqual(self.m.calls, [], argv)
        self.assertEqual(self.cf.writes, [])

    def test_ssh_destination_follows_double_dash(self):
        self.m = FakeMachine(self.cf, os_="Linux")
        self.m.connect_tunnel = lambda: self.tid("trl-fedora")
        self.assertEqual(self.run_cli("add", "trl-fedora", "--ssh", "trl-fedora.tail1234.ts.net"), 0, self.output)
        for argv, _, _ in self.m.calls:
            if argv[0] == "ssh":
                i = argv.index("trl-fedora.tail1234.ts.net")
                self.assertEqual(argv[i - 1], "--")
                self.assertEqual(i, len(argv) - 2)

    # (3) unroute matches route: path-scoped rules stay unless --all-paths.
    def test_unroute_keeps_path_rules_by_default(self):
        path_rule = {"hostname": "old.pl4m.com", "path": "^/api", "service": "http://127.0.0.1:4000"}
        self.cf.configs[self.tun]["ingress"].insert(0, path_rule)
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com"), 0, self.output)
        self.assertEqual(self.cf.configs[self.tun]["ingress"], [path_rule, {"service": "http_status:404"}])
        self.assertIn("--all-paths", self.err.getvalue())
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com", "--all-paths"), 0, self.output)
        self.assertEqual(self.cf.configs[self.tun]["ingress"], [{"service": "http_status:404"}])

    # (4) every write, rollback included, goes through CF.mutate.
    def test_every_write_goes_through_mutate(self):
        depth = {"n": 0}
        real_call, real_mutate = cft.CF.call, cft.CF.mutate

        def call(api, method, path, body=None, params=None):
            if method != "GET":
                self.assertGreater(depth["n"], 0, f"{method} {path} bypassed mutate()")
            return real_call(api, method, path, body, params)

        def mutate(api, *a, **kw):
            depth["n"] += 1
            try:
                return real_mutate(api, *a, **kw)
            finally:
                depth["n"] -= 1

        self.addCleanup(setattr, cft.CF, "call", real_call)
        self.addCleanup(setattr, cft.CF, "mutate", real_mutate)
        cft.CF.call, cft.CF.mutate = call, mutate
        self.m.curl = "HTTP/2 200\r\n\r\n"
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1)       # rollback: DELETE
        self.assertEqual(self.run_cli("route", "studio", "hosty.pl4m.com", "8080", "--replace"), 1)  # PATCH back
        self.assertTrue(any(m == "PATCH" for m, _, _ in self.cf.writes))
        self.assertEqual(self.run_cli("unroute", "studio", "old.pl4m.com", "--delete-access"), 0, self.output)
        self.assertEqual(self.run_cli("rm", "studio", "--force"), 0, self.output)


class DnsCheckTests(RouteBase):
    """route's Access check must not mistake a not-yet-resolvable name for a missing Access app."""

    def test_local_negative_cache_is_bypassed(self):
        # The hub's resolver cached NXDOMAIN for the new name; 1.1.1.1 already has it.
        self.m.local_nxdomain = True
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1, "record must survive a stale local cache")
        self.assertIn("302 to Access", self.output)
        doh = [a for a, _, _ in self.m.calls if any("dns-query" in x for x in a)]
        self.assertIn("cloudflare-dns.com:443:1.1.1.1", doh[0], "DoH itself must not use the local resolver")

    def test_dig_fallback_when_doh_fails(self):
        self.m.local_nxdomain, self.m.doh_ok = True, False
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1)
        self.assertTrue([a for a, _, _ in self.m.calls if a[0] == "dig" and "@1.1.1.1" in a])

    def test_unresolved_with_confirmed_access_app_keeps_record(self):
        # Even 1.1.1.1 doesn't have it yet; the Access app is in the API, so keep the record.
        self.m.public_ip, self.m.local_nxdomain = None, True
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1)
        self.assertIn("confirmed via the API", self.err.getvalue())
        self.assertEqual(self.sleeps, self.tries() - 1, "should retry before giving up")

    def test_unresolved_with_preexisting_wildcard_access_app_keeps_record(self):
        self.cf.add_app("*.pl4m.com", [{"id": "p", "reusable": True}])
        self.m.public_ip, self.m.has_dig, self.m.doh_ok = None, False, False
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1)

    def test_unresolved_without_confirmed_access_app_rolls_back(self):
        self.m.public_ip = None
        real = self.cf.route

        def lose_app(method, path, q, data):  # Access POST "succeeds" but nothing is stored
            if method == "POST" and path.endswith("/access/apps"):
                return {"id": "ghost", "domain": data["domain"]}
            return real(method, path, q, data)

        self.cf.route = lose_app
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1)
        self.assertEqual(self.records("api.pl4m.com"), [])

    def test_unresolved_with_policyless_access_app_rolls_back(self):
        self.cf.add_app("api.pl4m.com", [])  # exists, but gates nothing
        self.m.public_ip = None
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1)
        self.assertEqual(self.records("api.pl4m.com"), [])

    def test_answer_without_access_still_rolls_back(self):
        # Once anything answers without Access, an Access app in the API is not enough.
        self.m.local_nxdomain = True
        self.m.curl = "HTTP/2 200\r\n\r\n"
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1)
        self.assertEqual(self.records("api.pl4m.com"), [])

    def tries(self):
        return cft.Ctx(self.env, None, None, None, None).tries


class SshUserTests(Base):
    def test_ssh_user_at_host(self):
        self.m = FakeMachine(self.cf, os_="Linux")
        self.m.connect_tunnel = lambda: self.tid("trl-fedora")
        self.assertEqual(self.run_cli("add", "trl-fedora", "--ssh", "tyler@trl-fedora.tail1234.ts.net"), 0,
                         self.output)
        for argv, _, _ in self.m.calls:
            if argv[0] == "ssh":
                self.assertEqual(argv[-3:-1], ["--", "tyler@trl-fedora.tail1234.ts.net"])

    def test_bad_user_or_host_rejected(self):
        for dest in ("-oProxyCommand=x@host", "user@-oProxyCommand=x", "@host", "user@", "a@b@c",
                     "us er@host", "user@ho;st", "user@"):
            self.m.calls.clear()
            self.assertEqual(self.run_cli("add", "studio", f"--ssh={dest}"), 1, dest)
            self.assertIn("invalid ssh", self.err.getvalue(), dest)
            self.assertEqual(self.m.calls, [], dest)
        self.assertEqual(self.cf.writes, [])


class OAuthAccessTests(RouteBase):
    """Access apps with Managed OAuth answer non-browser clients with a 401 challenge."""

    def probes(self):
        return [a for a, _, _ in self.m.calls if a[0] == "curl" and "-sI" in a]

    def test_probe_asks_like_a_browser(self):
        self.m.access_oauth = "by-accept"
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1)
        for argv in self.probes():
            self.assertIn("Accept: text/html", argv[argv.index("-H") + 1:argv.index("-H") + 2])

    def test_oauth_401_challenge_is_protected(self):
        self.m.access_oauth = "always-401"
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1, "a gated hostname must not be rolled back")
        self.assertIn("401 Cloudflare-Access challenge", self.output)

    def test_oauth_401_capitalised_http1_header(self):
        self.m.curl = ('HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Cloudflare-Access '
                       'resource_metadata="https://x/.well-known/cloudflare-access-protected-resource/"\r\n\r\n')
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)

    def test_plain_401_is_unprotected(self):
        for resp in ("HTTP/2 401\r\ncontent-type: text/plain\r\n\r\n",
                     'HTTP/2 401\r\nwww-authenticate: Basic realm="origin"\r\n\r\n',
                     "HTTP/2 401\r\nx-www-authenticate: Cloudflare-Access\r\n\r\n",
                     "HTTP/2 401\r\nwww-authenticate: Bearer, Cloudflare-Access\r\n\r\n",
                     "HTTP/2 200\r\nwww-authenticate: Cloudflare-Access\r\n\r\n"):
            self.m.curl = resp
            self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 1, resp)
            self.assertEqual(self.records("api.pl4m.com"), [], resp)
            self.assertIn("did not redirect to Access", self.output)

    def test_browser_302_still_accepted(self):
        self.assertEqual(self.run_cli("route", "studio", "api.pl4m.com", "8080"), 0, self.output)
        self.assertEqual(len(self.records("api.pl4m.com")), 1)
        self.assertEqual(self.sleeps, 0)


# ── rm / ls / migrate ────────────────────────────────────────────────────────


class RmLsMigrateTests(Base):
    def test_rm_refuses_while_routed(self):
        tid = self.cf.add_tunnel("studio")
        self.cf.add_dns("CNAME", "api.pl4m.com", f"{tid}.cfargotunnel.com")
        self.assertEqual(self.run_cli("rm", "studio", "--local"), 1)
        self.assertIn("api.pl4m.com", self.output)
        self.assertEqual(self.cf.writes, [])
        self.assertEqual(self.mutating_scripts(), [])

    def test_rm_force_deletes_tunnel_but_not_dns(self):
        tid = self.cf.add_tunnel("studio", ingress=[{"hostname": "api.pl4m.com", "service": "http://127.0.0.1:1"},
                                                    {"service": "http_status:404"}])
        rid = self.cf.add_dns("CNAME", "api.pl4m.com", f"{tid}.cfargotunnel.com")
        self.assertEqual(self.run_cli("rm", "studio", "--local", "--force"), 0, self.output)
        self.assertNotIn(tid, self.cf.tunnels)
        self.assertIn(rid, self.cf.dns)

    def test_rm_uninstalls_then_deletes_only_that_tunnel(self):
        self.m = FakeMachine(self.cf, os_="Linux")
        keep = self.cf.add_tunnel("studio")
        self.m.connect_tunnel = lambda: self.tid("trl-fedora")
        self.run_cli("add", "trl-fedora")
        tid = self.tid("trl-fedora")
        self.cf.writes.clear()
        self.assertEqual(self.run_cli("rm", "trl-fedora", "--ssh", "trl-fedora"), 0, self.output)
        self.assertEqual(self.mutating_scripts()[-1], "uninstall-linux")
        self.assertNotIn(tid, self.cf.tunnels)
        self.assertIn(keep, self.cf.tunnels)
        self.assertTrue(all(tid in p for _, p, _ in self.cf.writes))

    def test_rm_unused_tunnel_without_host(self):
        tid = self.cf.add_tunnel("lk-hermes", src="local")
        self.assertEqual(self.run_cli("rm", "lk-hermes"), 0, self.output)
        self.assertNotIn(tid, self.cf.tunnels)
        self.assertEqual(self.m.calls, [])

    def test_rm_without_host_refuses_live_tunnel(self):
        self.cf.add_tunnel("studio", connected=True)
        self.assertEqual(self.run_cli("rm", "studio"), 1)
        self.assertIn("live connectors", self.output)

    def test_rm_dry_run(self):
        tid = self.cf.add_tunnel("studio")
        self.assertEqual(self.run_cli("rm", "studio", "--local", "--dry-run"), 0)
        self.assertIn(tid, self.cf.tunnels)
        self.assertEqual(self.cf.writes, [])
        self.assertEqual(self.mutating_scripts(), [])

    def test_ls(self):
        tid = self.cf.add_tunnel("studio", connected=True,
                                 ingress=[{"hostname": "api.pl4m.com", "service": "x"}, {"service": "http_status:404"}])
        self.cf.add_tunnel("voltus-hermes", src="local")
        self.cf.add_dns("CNAME", "my.pl4m.com", f"{tid}.cfargotunnel.com")
        self.assertEqual(self.run_cli("ls"), 0)
        lines = self.out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("NAME"))
        studio = next(line for line in lines if line.startswith("studio"))
        self.assertIn("remote", studio)
        self.assertIn("api.pl4m.com, my.pl4m.com", studio)
        self.assertIn("local", next(line for line in lines if line.startswith("voltus-hermes")))
        self.assertEqual(self.cf.writes, [])

    def test_migrate_prints_runbook_without_side_effects(self):
        self.assertEqual(self.run_cli("migrate", "studio", "--from", "hermes", "--local"), 0)
        text = self.out.getvalue()
        for needle in ("Migrate", "Rename", "cf-tunnel add studio --local", "cert.pem", "config.yml", ".json"):
            self.assertIn(needle, text)
        self.assertEqual(self.m.calls, [])
        self.assertEqual(self.cf.writes, [])

    def test_missing_api_token(self):
        del self.env["CLOUDFLARE_API_TOKEN"]
        self.assertEqual(self.run_cli("ls"), 1)
        self.assertIn("CLOUDFLARE_API_TOKEN", self.output)

    def test_api_token_from_secrets_file(self):
        path = Path(self.env["TOOLBELT_SECRETS_ENV"])
        path.write_text(f"CLOUDFLARE_API_TOKEN='{self.env.pop('CLOUDFLARE_API_TOKEN')}'\nCF_ZONE='pl4m.com'\n")
        self.assertEqual(self.run_cli("ls"), 0, self.output)


if __name__ == "__main__":
    unittest.main()
