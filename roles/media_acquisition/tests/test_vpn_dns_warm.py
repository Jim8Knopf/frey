#!/usr/bin/env python3
"""The DNS cache warmer: searches must never make the lookup that fails.

Measured 2026-12-07, 7 of 20 uncached lookups failed inside the VPN namespace
while cached names resolved instantly. An *arr search resolves five to seven
indexer hostnames and one failure reads to it as a failed indexer, so the
cheapest reliable fix is to make sure those names are already cached.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Environment, FileSystemLoader

EXTRAS = ["apibay.org", "api.knaben.org"]


class DnsWarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.textfile = self.root / "frey" / "metrics" / "textfile"
        self.textfile.mkdir(parents=True)
        self.health = self.root / "health"
        self.health.write_text("healthy")
        self.asked = self.root / "asked"
        self.indexers = self.root / "indexers.json"
        self.indexers.write_text(json.dumps([
            {"id": 1, "enable": True, "indexerUrls": ["https://one.test/"]},
            {"id": 2, "enable": True, "indexerUrls": ["https://two.test/"]},
            # Disabled, so it must not be warmed.
            {"id": 3, "enable": False, "indexerUrls": ["https://off.test/"]},
            # Already in the extras list: must not be asked for twice.
            {"id": 4, "enable": True, "indexerUrls": ["https://apibay.org/"]}]))
        # host -> how many attempts should fail before it resolves
        self.failures = self.root / "failures.json"
        self.failures.write_text("{}")

        templates = Path(__file__).parents[1] / "templates"
        # trim_blocks/lstrip_blocks exactly as Ansible renders, because that
        # is where the bug lived: a raw block at the end of a line has its
        # newline eaten and folds the next line into it. A plain Environment
        # renders it fine and `bash -n` passes, so the only way to catch this
        # class is to render the way the host does.
        env = Environment(loader=FileSystemLoader(str(templates)),
                          trim_blocks=True, lstrip_blocks=True)
        env.filters["bool"] = bool
        rendered = env.get_template("frey-vpn-dns-warm.sh.j2").render(
            frey={"base_dir": str(self.root / "frey")},
            media_acquisition={
                "vpn": {"container_name": "gluetun", "dns_warm_extra_hosts": EXTRAS},
                "services": {"prowlarr": {"port": 9696, "api_version": "v1"}}})
        self.script = self.root / "frey-vpn-dns-warm"
        self.script.write_text(rendered)
        self.script.chmod(0o755)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "logger").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "docker").write_text(
            f'#!/bin/sh\nexec python3 "{self.root / "docker_stub.py"}" "$@"\n')
        for name in ("logger", "docker"):
            (bin_dir / name).chmod(0o755)
        (self.root / "docker_stub.py").write_text(DOCKER_STUB % {
            "health": str(self.health), "asked": str(self.asked),
            "indexers": str(self.indexers), "failures": str(self.failures)})
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

    def run_warm(self, verb="warm"):
        return subprocess.run([str(self.script), verb], env=self.env,
                              capture_output=True, text=True)

    def asked_hosts(self):
        if not self.asked.exists():
            return []
        return self.asked.read_text().split()

    def metric(self, name):
        path = self.textfile / "media_vpn_dns_warm.prom"
        if not path.exists():
            return None
        for line in path.read_text().splitlines():
            if line.startswith(name + " "):
                return int(line.split()[-1])
        return None

    # -- tests ------------------------------------------------------------

    def test_it_warms_discovered_and_extra_hosts(self):
        """The site hosts come from Prowlarr; the extras are the API hosts the
        Cardigann definitions actually call, which are not the baseUrl."""
        self.run_warm()
        asked = self.asked_hosts()
        self.assertIn("one.test", asked)
        self.assertIn("two.test", asked)
        for host in EXTRAS:
            self.assertIn(host, asked)
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts"), 4)
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts_total"), 4)

    def test_a_bare_container_name_is_not_warmed(self):
        """Jackett's indexer is configured as http://gluetun:9117, which Docker
        resolves internally - it is not an upstream lookup and warming it
        gains nothing."""
        self.indexers.write_text(json.dumps([
            {"id": 1, "enable": True, "indexerUrls": ["http://gluetun:9117/x"]},
            {"id": 2, "enable": True, "indexerUrls": ["https://real.test/"]}]))
        self.run_warm()
        self.assertNotIn("gluetun", self.asked_hosts())
        self.assertIn("real.test", self.asked_hosts())

    def test_a_disabled_indexer_is_not_warmed(self):
        self.run_warm()
        self.assertNotIn("off.test", self.asked_hosts())

    def test_each_host_is_asked_for_once(self):
        """apibay.org is both discovered and an extra."""
        self.run_warm()
        asked = self.asked_hosts()
        self.assertEqual(asked.count("apibay.org"), 1)

    def test_an_unhealthy_tunnel_warms_nothing(self):
        """There is no cache to warm, and the lookups would only fail."""
        self.health.write_text("unhealthy")
        self.run_warm()
        self.assertEqual(self.asked_hosts(), [])
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts_total"), 0)

    def test_a_first_failure_is_retried_once(self):
        """The first failure is usually the upstream TLS connection being
        re-established; the retry rides the new one."""
        self.failures.write_text(json.dumps({"one.test": 1}))
        self.run_warm()
        self.assertEqual(self.asked_hosts().count("one.test"), 2)
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts"), 4)

    def test_a_host_that_never_resolves_is_counted_short(self):
        self.failures.write_text(json.dumps({"two.test": 99}))
        self.run_warm()
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts"), 3)
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts_total"), 4)

    def test_prowlarr_being_down_still_warms_the_extras(self):
        self.indexers.write_text("not json at all")
        self.run_warm()
        for host in EXTRAS:
            self.assertIn(host, self.asked_hosts())
        self.assertEqual(self.metric("frey_vpn_dns_warm_hosts_total"), len(EXTRAS))

    def test_monitoring_switched_off_writes_no_metric(self):
        for child in sorted(self.textfile.rglob("*"), reverse=True):
            child.unlink()
        self.textfile.rmdir()
        result = self.run_warm()
        self.assertEqual(result.returncode, 0)
        self.assertIn("one.test", self.asked_hosts())
        self.assertIsNone(self.metric("frey_vpn_dns_warm_hosts"))


DOCKER_STUB = r'''
import json, os, sys

HEALTH = %(health)r
ASKED = %(asked)r
INDEXERS = %(indexers)r
FAILURES = %(failures)r
args = sys.argv[1:]

if args[0] == "inspect":
    print(open(HEALTH).read().strip())
    sys.exit(0)

if args[0] == "exec":
    rest = args[1:]
    container = rest[0]
    if len(rest) > 1 and rest[1] == "nslookup":
        host = rest[2]
        with open(ASKED, "a") as fh:
            fh.write(host + "\n")
        try:
            budget = json.load(open(FAILURES))
        except ValueError:
            budget = {}
        left = int(budget.get(host, 0))
        if left > 0:
            budget[host] = left - 1
            with open(FAILURES, "w") as fh:
                json.dump(budget, fh)
            print(";; connection timed out; no servers could be reached")
            sys.exit(1)
        # A resolver that answered. NXDOMAIN exits non-zero in real nslookup,
        # which is why the caller must read the output.
        print("** server can't find %%s: NXDOMAIN" %% host)
        sys.exit(1)
    if container == "prowlarr":
        sys.stdout.write(open(INDEXERS).read())
        sys.exit(0)
    sys.exit(0)

sys.exit(1)
'''


if __name__ == "__main__":
    unittest.main()
