"""In-memory stand-in for the slice of the Cloudflare v4 API that cf-edge uses.

Plugged in as cf-edge's HTTP transport, so the tests never touch the network.
Every request is recorded in `log` as (method, path, params, body).
"""
import copy
import json
import re
import subprocess
import tempfile
import urllib.parse
import uuid
from pathlib import Path

API = "https://api.cloudflare.com/client/v4"
ACCOUNT = "acct0000000000000000000000000000"
ZONE_ID = "zone0000000000000000000000000000"


def _id():
    return uuid.uuid4().hex


class FakeCloudflare:
    def __init__(self, zone="pl4m.com"):
        self.zone = zone
        self.tunnels = []          # {id, name, remote_config}
        self.configs = {}          # tunnel id -> config
        self.tokens = {}           # tunnel id -> token
        self.dns = []              # {id, type, name, content, proxied}
        self.assoc = []
        self.ruleset = None        # {id, rules: [...]}
        self.apps = []             # {id, name, domain, self_hosted_domains}
        self.certs = []            # {id, common_name, status, certificate}
        self.log = []
        self._ca = None

    # ── helpers for tests ──
    def add_tunnel(self, name, remote=True):
        t = {"id": _id(), "name": name, "remote_config": remote}
        self.tunnels.append(t)
        self.tokens[t["id"]] = "eyJ-SECRET-TUNNEL-TOKEN-" + t["id"]
        return t

    def add_dns(self, type_, name, content, proxied=True):
        r = {"id": _id(), "type": type_, "name": name, "content": content, "proxied": proxied}
        self.dns.append(r)
        return r

    def add_app(self, name, *domains):
        a = {"id": _id(), "name": name, "domain": domains[0], "self_hosted_domains": list(domains)}
        self.apps.append(a)
        return a

    def snapshot(self):
        return copy.deepcopy({k: getattr(self, k) for k in
                              ("tunnels", "configs", "dns", "assoc", "ruleset", "apps", "certs")})

    def writes(self):
        return [e for e in self.log if e[0] != "GET"]

    # ── transport ──
    def __call__(self, method, url, headers, data):
        assert url.startswith(API), url
        u = urllib.parse.urlsplit(url)
        path = u.path[len(urllib.parse.urlsplit(API).path):]
        params = dict(urllib.parse.parse_qsl(u.query))
        body = json.loads(data) if data else None
        self.log.append((method, path, params, body))
        try:
            status, result = self.route(method, path, params, body)
        except KeyError:
            return 404, json.dumps({"success": False, "errors": [{"code": 404, "message": "not found"}]}).encode()
        doc = {"success": True, "errors": [], "result": result}
        if isinstance(result, list) and method == "GET":
            per, page = int(params.get("per_page", 50)), int(params.get("page", 1))
            doc["result"] = result[(page - 1) * per: page * per]
            doc["result_info"] = {"page": page, "per_page": per, "total_count": len(result),
                                  "total_pages": max(1, -(-len(result) // per))}
        return status, json.dumps(doc).encode()

    def route(self, method, path, params, body):
        a, z = ACCOUNT, ZONE_ID
        m = re.fullmatch
        if method == "GET" and path == "/zones":
            return 200, [{"id": z, "name": self.zone}] if params.get("name") == self.zone else []
        if path == f"/accounts/{a}/cfd_tunnel":
            if method == "GET":
                ts = self.tunnels
                if "name" in params:
                    ts = [t for t in ts if t["name"] == params["name"]]
                return 200, ts
            if method == "POST":
                assert body["config_src"] == "cloudflare"
                t = self.add_tunnel(body["name"], remote=True)
                return 200, t
        r = m(rf"/accounts/{a}/cfd_tunnel/(\w+)/configurations", path)
        if r:
            tid = r.group(1)
            self._tunnel(tid)
            if method == "GET":
                return 200, {"tunnel_id": tid, "config": self.configs.get(tid, {})}
            if method == "PUT":
                self.configs[tid] = body["config"]
                return 200, {"tunnel_id": tid, "config": body["config"]}
        r = m(rf"/accounts/{a}/cfd_tunnel/(\w+)/token", path)
        if r and method == "GET":
            self._tunnel(r.group(1))
            return 200, self.tokens[r.group(1)]
        if path == f"/zones/{z}/dns_records":
            if method == "GET":
                return 200, self.dns
            if method == "POST":
                rec = dict(body, id=_id())
                self.dns.append(rec)
                return 200, rec
        r = m(rf"/zones/{z}/dns_records/(\w+)", path)
        if r and method == "PATCH":
            rec = self._find(self.dns, r.group(1))
            rec.update(body)
            return 200, rec
        if path == f"/zones/{z}/certificate_authorities/hostname_associations":
            if method == "GET":
                return 200, {"hostnames": list(self.assoc)}
            if method == "PUT":
                self.assoc = list(body["hostnames"])
                return 200, {"hostnames": self.assoc}
        if path == f"/zones/{z}/rulesets/phases/http_request_firewall_custom/entrypoint":
            if method == "GET":
                if self.ruleset is None:
                    raise KeyError
                return 200, self.ruleset
            if method == "PUT":
                self.ruleset = {"id": _id(), "rules": [dict(r, id=_id()) for r in body["rules"]]}
                return 200, self.ruleset
        if self.ruleset and path == f"/zones/{z}/rulesets/{self.ruleset['id']}/rules" and method == "POST":
            self.ruleset["rules"].append(dict(body, id=_id()))
            return 200, self.ruleset
        r = m(rf"/zones/{z}/rulesets/(\w+)/rules/(\w+)", path)
        if r and self.ruleset and r.group(1) == self.ruleset["id"]:
            rule = self._find(self.ruleset["rules"], r.group(2))
            if method == "PATCH":
                rule.update(body)
                return 200, self.ruleset
            if method == "DELETE":
                self.ruleset["rules"].remove(rule)
                return 200, self.ruleset
        if path == f"/accounts/{a}/access/apps" and method == "GET":
            return 200, self.apps
        r = m(rf"/accounts/{a}/access/apps/(\w+)", path)
        if r and method == "DELETE":
            self.apps.remove(self._find(self.apps, r.group(1)))
            return 200, {"id": r.group(1)}
        if path == f"/zones/{z}/client_certificates":
            if method == "GET":
                st = params.get("status")
                return 200, [c for c in self.certs if not st or c["status"] == st]
            if method == "POST":
                cert = {"id": _id(), "status": "active", "expires_on": "2036-12-15T00:00:00Z",
                        "common_name": self._cn(body["csr"]), "certificate": self._sign(body["csr"])}
                self.certs.append(cert)
                return 200, cert
        r = m(rf"/zones/{z}/client_certificates/(\w+)", path)
        if r and method == "DELETE":
            c = self._find(self.certs, r.group(1))
            c["status"] = "revoked"
            return 200, c
        raise KeyError(path)

    def _tunnel(self, tid):
        return self._find(self.tunnels, tid)

    @staticmethod
    def _find(items, id_):
        for x in items:
            if x["id"] == id_:
                return x
        raise KeyError(id_)

    @staticmethod
    def _cn(csr):
        out = subprocess.run(["openssl", "req", "-noout", "-subject", "-nameopt", "multiline"],
                             input=csr, capture_output=True, text=True, check=True).stdout
        return re.search(r"commonName\s*=\s*(\S+)", out).group(1)

    def _sign(self, csr):
        """Sign the CSR with a throwaway CA, like Cloudflare's managed CA would."""
        tmp = Path(tempfile.mkdtemp())
        if not self._ca:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                            "-subj", "/CN=fake-cloudflare-ca", "-keyout", tmp / "ca.key", "-out", tmp / "ca.pem"],
                           check=True, capture_output=True)
            self._ca = tmp
        (tmp / "req.csr").write_text(csr)
        return subprocess.run(["openssl", "x509", "-req", "-in", tmp / "req.csr", "-CA", self._ca / "ca.pem",
                               "-CAkey", self._ca / "ca.key", "-CAcreateserial", "-days", "2"],
                              check=True, capture_output=True, text=True).stdout
