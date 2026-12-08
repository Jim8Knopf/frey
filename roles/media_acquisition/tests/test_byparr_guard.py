#!/usr/bin/env python3
"""Exercise the Byparr guard against a simulated wedged container.

The fault being guarded against leaves the container alive: `oom_kill 0`,
`docker ps` showing it Up, and the damage landing on the HOST rather than on
Byparr. So the only honest signals are Docker's own health verdict and the
cgroup's usage against its limit, and these tests drive the script through a
stubbed `docker` plus a fixture /proc and /sys/fs/cgroup tree.

The case that matters most is the negative one: Byparr is EXPECTED to reach
for its extra GiB mid-solve, and restarting it then would drop a solve a *arr
is waiting on and hand Prowlarr a failed indexer test. So "at the ceiling"
must not be enough on its own -- it has to persist.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Template

MEM_PERCENT = 97
MEM_CHECKS = 3
LIMIT = 2 * 1024 * 1024 * 1024
CGROUP_REL = "/system.slice/docker-abc.scope"


class ByparrGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "frey"
        self.textfile = self.base / "metrics" / "textfile"
        self.textfile.mkdir(parents=True)
        self.state = self.root / "state"
        self.proc = self.root / "proc"
        self.cgroup = self.root / "cgroup"
        self.restart_calls = self.root / "restart_calls"
        self.inspect_out = self.root / "inspect_out"
        self.inspect_rc = self.root / "inspect_rc"
        self.inspect_rc.write_text("0")
        self.flock_rc = self.root / "flock_rc"
        self.flock_rc.write_text("0")

        source = (Path(__file__).parents[1] / "templates"
                  / "frey-byparr-guard.sh.j2")
        rendered = Template(source.read_text()).render(
            frey={"base_dir": str(self.base)},
            media_acquisition={
                "services": {"byparr": {"enabled": True,
                                        "container_name": "byparr"}},
                "byparr_guard": {
                    "lock_file": str(self.root / "lock"),
                    "memory_percent": MEM_PERCENT,
                    "memory_checks": MEM_CHECKS,
                    "interval": "2min",
                },
            },
        )
        self.script = self.root / "frey-byparr-guard"
        self.script.write_text(rendered)
        self.script.chmod(0o755)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stubs = {
            "logger": "#!/bin/sh\nexit 0\n",
            # flock passes its command through, so the guard's restart is only
            # reached when the lock was acquired -- which is what lets the
            # lock-contention test assert that nothing was restarted.
            "flock": f'''#!/bin/sh
rc=$(cat "{self.flock_rc}")
[ "$rc" = 0 ] || exit "$rc"
while [ $# -gt 0 ]; do
  case "$1" in
    -n) shift ;;
    -E) shift 2 ;;
    *) break ;;
  esac
done
shift
exec "$@"
''',
            "docker": f'''#!/bin/sh
case "$1" in
  inspect)
    rc=$(cat "{self.inspect_rc}")
    [ "$rc" = 0 ] || exit "$rc"
    cat "{self.inspect_out}" ;;
  restart)
    echo "$2" >> "{self.restart_calls}" ;;
esac
''',
        }
        for name, body in stubs.items():
            path = bin_dir / name
            path.write_text(body)
            path.chmod(0o755)

        self.env = dict(os.environ)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"
        self.env["FREY_BYPARR_GUARD_STATE_DIR"] = str(self.state)
        self.env["FREY_BYPARR_GUARD_PROC"] = str(self.proc)
        self.env["FREY_BYPARR_GUARD_CGROUP"] = str(self.cgroup)

    # -- helpers ----------------------------------------------------------

    def place(self, health="healthy", pid=100, used_pct=20, limit=LIMIT):
        """Describe the container Docker and the cgroup would report."""
        self.inspect_out.write_text(f"{health} {pid}\n")
        if pid:
            d = self.proc / str(pid)
            d.mkdir(parents=True, exist_ok=True)
            (d / "cgroup").write_text(f"0::{CGROUP_REL}\n")
        cg = self.cgroup / CGROUP_REL.lstrip("/")
        cg.mkdir(parents=True, exist_ok=True)
        if limit is None:
            (cg / "memory.max").write_text("max\n")
            (cg / "memory.current").write_text(str(used_pct) + "\n")
        else:
            (cg / "memory.max").write_text(str(limit) + "\n")
            (cg / "memory.current").write_text(str(limit * used_pct // 100) + "\n")

    def run_guard(self, mode="heal"):
        return subprocess.run([str(self.script), mode], env=self.env,
                              capture_output=True, text=True)

    def restarts(self):
        if not self.restart_calls.exists():
            return []
        return self.restart_calls.read_text().split()

    def metrics(self):
        f = self.textfile / "media_byparr_guard.prom"
        return f.read_text() if f.exists() else ""

    def streak(self):
        f = self.state / "at_ceiling"
        return int(f.read_text().strip()) if f.exists() else 0

    # -- the container is not there to repair -----------------------------

    def test_absent_container_is_not_a_fault(self):
        self.inspect_rc.write_text("1")
        self.assertEqual(self.run_guard().returncode, 0)
        self.assertEqual(self.restarts(), [])
        self.assertIn('frey_byparr_guard_state{state="absent"} 1', self.metrics())

    def test_stopped_container_is_left_alone(self):
        # frey-media-gate stops these on purpose when the van is off-grid.
        self.place(health="healthy", pid=0)
        self.run_guard()
        self.assertEqual(self.restarts(), [])
        self.assertIn('frey_byparr_guard_state{state="stopped"} 1', self.metrics())

    # -- the healthy case must never be touched ---------------------------

    def test_healthy_and_idle_is_left_alone(self):
        self.place(health="healthy", used_pct=20)
        self.run_guard()
        self.assertEqual(self.restarts(), [])
        self.assertIn('frey_byparr_wedged 0', self.metrics())

    def test_single_spike_at_the_ceiling_does_not_restart(self):
        """A solve legitimately reaches for the extra GiB. 52-66s of that must
        not be read as a leak."""
        self.place(health="healthy", used_pct=99)
        for _ in range(MEM_CHECKS - 1):
            self.run_guard()
        self.assertEqual(self.restarts(), [])
        self.assertEqual(self.streak(), MEM_CHECKS - 1)

    def test_streak_resets_when_memory_falls_back(self):
        self.place(health="healthy", used_pct=99)
        self.run_guard()
        self.run_guard()
        self.assertEqual(self.streak(), 2)
        self.place(health="healthy", used_pct=30)
        self.run_guard()
        self.assertEqual(self.streak(), 0)
        self.assertEqual(self.restarts(), [])

    def test_uncapped_container_never_trips_the_ceiling_rule(self):
        self.place(health="healthy", used_pct=99, limit=None)
        for _ in range(MEM_CHECKS + 2):
            self.run_guard()
        self.assertEqual(self.restarts(), [])

    # -- the faults it exists for -----------------------------------------

    def test_unhealthy_restarts_immediately(self):
        """What 2026-12-07 actually looked like: Up 17 hours (unhealthy)."""
        self.place(health="unhealthy", used_pct=99)
        self.run_guard()
        self.assertEqual(self.restarts(), ["byparr"])
        self.assertIn('frey_byparr_guard_state{state="repaired"} 1', self.metrics())
        self.assertIn('frey_byparr_guard_repairs_total 1', self.metrics())

    def test_sustained_ceiling_restarts_even_while_healthy(self):
        """The gap the health check misses: a leak that still answers /docs."""
        self.place(health="healthy", used_pct=99)
        for _ in range(MEM_CHECKS):
            self.run_guard()
        self.assertEqual(self.restarts(), ["byparr"])

    def test_repair_resets_the_streak_so_it_does_not_loop(self):
        self.place(health="healthy", used_pct=99)
        for _ in range(MEM_CHECKS):
            self.run_guard()
        self.assertEqual(self.restarts(), ["byparr"])
        self.assertEqual(self.streak(), 0)

    # -- it must not fight the tunnel rebuild -----------------------------

    def test_lock_contention_skips_rather_than_restarting(self):
        """Byparr is a service:gluetun client that the Riseup helper and the
        namespace guard both recreate. Restarting underneath them is the one
        way this guard could do harm."""
        self.flock_rc.write_text("75")
        self.place(health="unhealthy", used_pct=99)
        rc = self.run_guard().returncode
        self.assertEqual(rc, 0)
        self.assertEqual(self.restarts(), [])
        self.assertIn('frey_byparr_guard_state{state="wedged"} 1', self.metrics())
        self.assertIn('frey_byparr_guard_repairs_total 0', self.metrics())

    def test_failed_restart_is_reported_not_counted(self):
        self.flock_rc.write_text("1")
        self.place(health="unhealthy", used_pct=99)
        self.run_guard()
        self.assertEqual(self.restarts(), [])
        self.assertIn('frey_byparr_guard_state{state="failed"} 1', self.metrics())
        self.assertIn('frey_byparr_guard_repairs_total 0', self.metrics())

    # -- status changes nothing -------------------------------------------

    def test_status_never_restarts(self):
        self.place(health="unhealthy", used_pct=99)
        out = self.run_guard("status").stdout
        self.assertEqual(self.restarts(), [])
        self.assertIn("WEDGED", out)

    def test_status_reports_a_healthy_container_as_ok(self):
        self.place(health="healthy", used_pct=20)
        out = self.run_guard("status").stdout
        self.assertIn("verdict: ok", out)


if __name__ == "__main__":
    unittest.main()
