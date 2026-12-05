#!/usr/bin/env python3
"""Exercise indexer recovery with simulated uplink and Servarr responses."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Environment, FileSystemLoader


class MediaGateRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.calls = root / "calls"
        self.valid = root / "valid"
        self.connectivity = root / "connectivity"
        self.metered = root / "metered"
        self.metered.write_text("no")
        # The VPN namespace resolver, as tunnel_dns_is_answering() sees it.
        # Healthy by default; "broken" makes it time out.
        self.tunnel_dns = root / "tunnel_dns"
        self.tunnel_dns.write_text("ok")
        self.dns_probes = root / "dns_probes"
        self.docker_calls = root / "docker_calls"
        self.connectivity.write_text("full")
        self.valid.write_text("false")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        commands = {
            "nmcli": f'#!/bin/sh\ncase "$*" in *GENERAL.METERED*) printf "GENERAL.METERED:"; cat "{self.metered}" ;; *) cat "{self.connectivity}" ;; esac\n',
            "logger": "#!/bin/sh\nexit 0\n",
            # qBittorrent is deliberately unavailable throughout this test.
            "curl": "#!/bin/sh\nexit 1\n",
            "docker": f'''#!/bin/sh
case "$*" in
  *nslookup*)
    for word in "$@"; do case "$word" in frey-dnsprobe-*) echo "$word" >> "{self.dns_probes}" ;; esac; done
    if [ "$(cat "{self.tunnel_dns}")" = ok ]; then
      echo "** server can't find probe: NXDOMAIN"
    else
      echo ";; connection timed out; no servers could be reached"
    fi
    exit 1 ;;
  inspect*) printf true ;;
  stop*|start*) echo "$*" >> "{self.docker_calls}" ;;
  *API_ENDPOINT=health*) printf '%s' '[{{"source":"IndexerSearchCheck"}}]' ;;
  *API_ENDPOINT=indexer/test*)
    body=$(cat)
    echo "$body" >> "{self.calls}"
    case "$body" in *slow*) printf '{{"isValid":%s}}' "$(cat "{self.valid}")" ;; *) printf '{{}}' ;; esac ;;
  *API_ENDPOINT=indexer*) printf '%s' '[{{"name":"slow","enable":true}},{{"name":"working","enable":true}},{{"name":"interactive","enableAutomaticSearch":false,"enableInteractiveSearch":true}},{{"name":"disabled","enable":false}}]' ;;
esac
''',
        }
        for name, body in commands.items():
            path = bin_dir / name
            path.write_text(body)
            path.chmod(0o755)
        template_dir = Path(__file__).resolve().parents[1] / "templates"
        services = {
            "prowlarr": {"enabled": True, "port": 9696, "api_version": "v1"},
            "sonarr": {"enabled": False},
            "radarr": {"enabled": False},
            "lidarr": {"enabled": True, "port": 8686, "api_version": "v1"},
            "slskd": {"enabled": True},
        }
        environment = Environment(loader=FileSystemLoader(template_dir))
        environment.filters["bool"] = bool
        script = environment.get_template(
            "frey-media-gate.sh.j2"
        ).render(
            media_acquisition={"uplink_gating": {"mode": "pause", "grace_seconds": 300,
                               "metered_down_limit_kib": 256, "metered_up_limit_kib": 64,
                               "dns_probe_domain": "cloudflare.com"},
                               "vpn": {"container_name": "gluetun"},
                               "services": services},
            media_vpn={"enabled": True},
            network_gateway={"upstream": {"interface": "wlan1"}},
            frey={"service_address": "127.0.0.1", "local_domain": "frey"},
        ).replace("STATE_DIR=/run/frey-media-gate", f"STATE_DIR={self.state}")
        self.script = root / "gate"
        self.script.write_text(script)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

    def apply(self):
        subprocess.run(["bash", str(self.script), "apply"], env=self.env, check=True)

    def test_failed_result_is_retried_and_outage_resets_cooldown(self):
        self.apply()
        self.assertFalse((self.state / "prowlarr-validated").exists())
        self.assertEqual(len(self.calls.read_text().splitlines()), 6)
        self.assertEqual(sum('working' in line for line in self.calls.read_text().splitlines()), 2)
        self.assertEqual(sum('interactive' in line for line in self.calls.read_text().splitlines()), 2)
        self.assertNotIn('disabled', self.calls.read_text())
        self.assertFalse((self.state / "lidarr-validated").exists())
        self.apply()
        self.assertEqual(len(self.calls.read_text().splitlines()), 6)
        self.connectivity.write_text("none")
        self.apply()
        self.valid.write_text("true")
        self.connectivity.write_text("full")
        self.apply()
        self.assertTrue((self.state / "prowlarr-validated").exists())
        self.assertTrue((self.state / "lidarr-validated").exists())
        self.assertEqual(len(self.calls.read_text().splitlines()), 12)

    def test_broken_tunnel_dns_skips_indexer_revalidation(self):
        """The 2026-12-05 ban amplifier.

        Prowlarr's backoff escalates per consecutive failure, so revalidating
        into a dead resolver does not merely fail -- it pushes every
        disabledTill further out. Five indexers that had all failed one minute
        after this function ran were spread across +15min, +3h, +6h, +24h and
        +24h, and the cause was EAI_AGAIN on an indexer API hostname, not the
        indexers. Not testing is strictly better than testing here.
        """
        self.tunnel_dns.write_text("broken")
        self.apply()
        self.assertFalse(self.calls.exists(), "no indexer may be tested")
        # And no validated marker is invented either.
        self.assertFalse((self.state / "prowlarr-validated").exists())

    def test_a_skipped_revalidation_retries_as_soon_as_dns_returns(self):
        """It is a test NOT ATTEMPTED, not a failed one, so the per-service
        cooldown must not be started -- otherwise a momentary resolver blip
        would cost a full INDEXER_RETRY_SECONDS of not searching."""
        self.tunnel_dns.write_text("broken")
        self.apply()
        self.assertFalse((self.state / "prowlarr-last-test").exists())
        self.tunnel_dns.write_text("ok")
        self.apply()
        self.assertTrue(self.calls.exists())
        self.assertEqual(len(self.calls.read_text().splitlines()), 6)

    def test_the_dns_probe_is_uncacheable(self):
        """A known hostname answers from cache long after the upstream died,
        and a reserved TLD is answered locally without consulting it at all.
        Both were measured giving false confidence on 2026-12-05."""
        self.apply()
        probes = self.dns_probes.read_text().split()
        self.assertTrue(probes)
        for name in probes:
            self.assertTrue(name.startswith("frey-dnsprobe-"), name)
            self.assertTrue(name.endswith(".cloudflare.com"), name)
            self.assertNotIn(".invalid", name)

    def test_metered_soulseek_is_stopped_and_resumed(self):
        self.metered.write_text("yes")
        self.apply()
        self.assertTrue((self.state / "slskd-gated").exists())
        self.assertTrue((self.state / "soularr-gated").exists())
        self.metered.write_text("no")
        self.apply()
        self.assertFalse((self.state / "slskd-gated").exists())
        self.assertFalse((self.state / "soularr-gated").exists())
        self.assertEqual(self.docker_calls.read_text().splitlines(),
                         ["stop soularr", "stop slskd", "start slskd", "start soularr"])


if __name__ == "__main__":
    unittest.main()
