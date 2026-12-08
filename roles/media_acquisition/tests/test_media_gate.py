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
        # "no": only the "slow" indexer fails. "yes": every indexer fails.
        self.allfail = root / "allfail"
        self.allfail.write_text("no")
        # What each *arr reports on /health.
        self.health = root / "health"
        self.health.write_text('[{"source":"IndexerSearchCheck"}]')
        self.docker_calls = root / "docker_calls"
        # Byparr's Docker health, as solver_is_available() sees it. Healthy by
        # default, so every pre-existing test keeps its original behaviour.
        self.solver_health = root / "solver_health"
        self.solver_health.write_text("healthy")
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
  inspect*Health*byparr*) cat "{self.solver_health}" ;;
  inspect*) printf true ;;
  stop*|start*) echo "$*" >> "{self.docker_calls}" ;;
  *API_ENDPOINT=health*) cat "{self.health}" ;;
  *API_ENDPOINT=indexer/test*)
    body=$(cat)
    echo "$body" >> "{self.calls}"
    if [ "$(cat "{self.allfail}")" = yes ]; then printf '{{"isValid":false}}'
    else case "$body" in *slow*) printf '{{"isValid":%s}}' "$(cat "{self.valid}")" ;; *) printf '{{}}' ;; esac
    fi ;;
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
            "byparr": {"enabled": True, "container_name": "byparr"},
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
            # "slow" is the indexer behind the solver, which makes it the one
            # that must not be tested while the solver is down - and it is
            # also the one the stub fails, so a regression shows up as a
            # ban-earning test appearing in self.calls.
            media_indexers=[{"name": "slow", "cloudflare": True},
                            {"name": "working"}],
            media_vpn={"enabled": True},
            network_gateway={"upstream": {"interface": "wlan1"}},
            frey={"service_address": "127.0.0.1", "local_domain": "frey"},
        ).replace("STATE_DIR=/run/frey-media-gate", f"STATE_DIR={self.state}")
        self.script = root / "gate"
        self.script.write_text(script)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

    def apply(self):
        subprocess.run(["bash", str(self.script), "apply"], env=self.env, check=True)

    def test_one_dead_indexer_does_not_prevent_validation(self):
        """ANY indexer answering means the outage is over.

        Requiring ALL of them was the engine of a ban storm. This setup always
        has a permanently dead public tracker - measured 2026-12-07, yts.mx
        failed from the host too - so revalidation could never succeed, the
        -validated marker was never written, and the gate re-tested every
        indexer every INDEXER_RETRY_SECONDS forever. Each of those tests can
        fail in a bad window and earn a fresh escalating ban on a HEALTHY
        indexer, which is how all seven ended up banned on a 43ms link.
        """
        self.apply()
        # "slow" fails; "working" and "interactive" answer, so the outage is over.
        self.assertTrue((self.state / "prowlarr-validated").exists())
        self.assertTrue((self.state / "lidarr-validated").exists())
        tested = len(self.calls.read_text().splitlines())
        # And the marker stops the retest loop: a second run tests nothing.
        self.apply()
        self.assertEqual(len(self.calls.read_text().splitlines()), tested)

    def test_solver_backed_indexer_is_not_tested_while_the_solver_is_down(self):
        """A test the solver cannot pass is not a test, it is a 24-hour ban.

        Measured 2026-12-08: Byparr had leaked Firefox processes until its pid
        cgroup refused forks (462 of 512, `pids.events: max 138`), so every
        1337x check returned `Page.goto: Target page, context or browser has
        been closed`. Docker had Byparr marked unhealthy throughout, and this
        function revalidated anyway - from Prowlarr at 14:39, Sonarr at 14:40
        and Lidarr at 14:41 - moving 1337x's disabledTill to failure+24h each
        time. Prowlarr's backoff is reset in full by every failed retry, so
        the retrying is what kept the ban alive, not the original outage.
        """
        self.solver_health.write_text("unhealthy")
        self.apply()
        tested = self.calls.read_text()
        # "slow" wears cloudflare: true, so it must not have been touched.
        self.assertNotIn("slow", tested)
        # ...while everything that does not need the solver still revalidates,
        # which is the whole point of skipping narrowly rather than bailing out.
        self.assertIn("working", tested)
        self.assertTrue((self.state / "prowlarr-validated").exists())

    def test_solver_backed_indexer_is_tested_once_the_solver_is_healthy(self):
        """The converse, so the skip cannot quietly become permanent.

        Without this, a guard that always skipped would pass the test above
        and silently stop the solver-backed indexer from ever recovering.
        """
        self.solver_health.write_text("healthy")
        self.apply()
        self.assertIn("slow", self.calls.read_text())

    def test_every_indexer_failing_is_not_validated_and_is_retried(self):
        """A real outage must still be retried rather than declared fine."""
        self.allfail.write_text("yes")
        self.apply()
        self.assertFalse((self.state / "prowlarr-validated").exists())
        first = len(self.calls.read_text().splitlines())
        self.assertGreater(first, 0)
        # Losing the uplink clears the cooldown, so recovery retests at once.
        self.connectivity.write_text("none")
        self.apply()
        self.allfail.write_text("no")
        self.connectivity.write_text("full")
        self.apply()
        self.assertTrue((self.state / "prowlarr-validated").exists())
        self.assertGreater(len(self.calls.read_text().splitlines()), first)

    def test_some_indexers_down_is_not_a_reason_to_keep_retesting(self):
        """IndexerStatusCheck and IndexerLongTermStatusCheck mean SOME indexer
        is down - the standing condition of a public-tracker setup. Treating
        them as failure held status at "failed" forever, which defeated the
        -validated marker and kept the retest loop running."""
        self.health.write_text(
            '[{"source":"IndexerLongTermStatusCheck"},{"source":"IndexerStatusCheck"}]')
        self.apply()
        self.assertTrue((self.state / "prowlarr-validated").exists())
        tested = len(self.calls.read_text().splitlines())
        # Age the per-service cooldown out, so the ONLY thing that can stop
        # another sweep is the validated marker plus a healthy verdict. Without
        # this the 1800s cooldown masks the behaviour and the test cannot bite.
        for stamp in self.state.glob("*-last-test"):
            stamp.unlink()
        self.apply()
        self.assertEqual(len(self.calls.read_text().splitlines()), tested,
                         "a down tracker must not trigger another sweep")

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
