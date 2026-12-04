#!/usr/bin/env python3
"""Exercise the VPN namespace guard against simulated namespace drift.

The fault being guarded against is invisible to every normal check -- the
containers stay `Up (healthy)`, `docker inspect` still reports
`container:<id>` matching Gluetun, and only the netns inode under /proc
differs. So these tests drive the script through a stubbed `docker` and
`readlink` and assert on what it would actually recreate.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Template

CLIENTS = ["qbittorrent", "prowlarr", "slskd", "jackett", "byparr"]


class VpnNetnsGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "frey"
        self.textfile = self.base / "metrics" / "textfile"
        self.textfile.mkdir(parents=True)
        self.state = self.root / "state"
        self.compose_calls = self.root / "compose_calls"
        self.inspect_out = self.root / "inspect_out"
        self.ns_map = self.root / "ns_map"
        self.after = self.root / "inspect_after"
        self.compose_rc = self.root / "compose_rc"
        self.compose_rc.write_text("0")
        self.flock_rc = self.root / "flock_rc"
        self.flock_rc.write_text("0")
        self.ns_entries = {}

        source = Path(__file__).parents[1] / "templates" / "frey-vpn-netns-guard.sh.j2"
        rendered = Template(source.read_text()).render(
            frey={"base_dir": str(self.base)},
            media_acquisition={
                "stack_dir": str(self.root / "stack"),
                "vpn": {"container_name": "gluetun"},
                "netns_guard": {"lock_file": str(self.root / "lock")},
                "services": {n: {"enabled": True, "container_name": n} for n in CLIENTS},
            },
        )
        self.script = self.root / "frey-vpn-netns-guard"
        self.script.write_text(rendered)
        self.script.chmod(0o755)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stubs = {
            "logger": "#!/bin/sh\nexit 0\n",
            # Namespace lookup: map a pid to an inode through a table, exactly
            # as readlink /proc/<pid>/ns/net would.
            "readlink": f'''#!/bin/sh
pid=$(echo "$1" | sed -n 's|^/proc/\\([0-9]*\\)/ns/net$|\\1|p')
[ -n "$pid" ] || exit 1
ns=$(awk -v p="$pid" '$1==p {{print $2; exit}}' "{self.ns_map}")
[ -n "$ns" ] || exit 1
printf '%s\\n' "$ns"
''',
            "flock": f'#!/bin/sh\nexit "$(cat "{self.flock_rc}")"\n',
            "docker": f'''#!/bin/sh
case "$1" in
  inspect) cat "{self.inspect_out}" ;;
  compose)
    echo "$*" >> "{self.compose_calls}"
    rc=$(cat "{self.compose_rc}")
    if [ "$rc" = 0 ] && [ -r "{self.after}" ]; then
      cp "{self.after}" "{self.inspect_out}"
    fi
    exit "$rc" ;;
esac
''',
        }
        for name, body in stubs.items():
            path = bin_dir / name
            path.write_text(body)
            path.chmod(0o755)
        self.env = dict(os.environ)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"
        self.env["FREY_NETNS_GUARD_STATE_DIR"] = str(self.state)

    # -- helpers ----------------------------------------------------------

    def place(self, mapping, target=None):
        """mapping: container -> (pid, namespace) or (pid, None) for stopped.

        The pid->namespace table accumulates across calls, keyed by pid, so
        the before and after states can both be described without the stub
        ever seeing two namespaces for one pid.
        """
        lines = []
        for name, (pid, ns) in mapping.items():
            lines.append("/%s %s" % (name, pid))
            if ns is not None:
                self.ns_entries[str(pid)] = ns
        (target or self.inspect_out).write_text("\n".join(lines) + "\n")
        self.ns_map.write_text(
            "".join("%s %s\n" % kv for kv in sorted(self.ns_entries.items())))

    def all_together(self, ns="net:[1]", start=100):
        return {name: (start + i, ns)
                for i, name in enumerate(["gluetun"] + CLIENTS)}

    def run_guard(self, verb="heal"):
        return subprocess.run([str(self.script), verb], env=self.env,
                              capture_output=True, text=True)

    def metric(self, name):
        path = self.textfile / "media_vpn_netns.prom"
        if not path.exists():
            return None
        for line in path.read_text().splitlines():
            if line.startswith(name + " ") or line.startswith(name + "{"):
                return line
        return None

    def recreated(self):
        if not self.compose_calls.exists():
            return []
        call = self.compose_calls.read_text().split()
        return [w for w in call if w in CLIENTS]

    # -- tests ------------------------------------------------------------

    def test_nothing_is_recreated_when_every_client_shares_the_namespace(self):
        """The timer runs every minute: a no-op must stay a no-op."""
        self.place(self.all_together())
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.metric("frey_vpn_clients_stranded"),
                         "frey_vpn_clients_stranded 0")
        self.assertEqual(self.metric('frey_vpn_netns_guard_state{state="ok"}'),
                         'frey_vpn_netns_guard_state{state="ok"} 1')

    def test_a_client_left_in_the_old_namespace_is_recreated(self):
        """The 2026-12-02 fault: Gluetun moved, the clients did not."""
        state = self.all_together()
        state["qbittorrent"] = (200, "net:[2]")
        self.place(state)
        self.place(self.all_together(), target=self.after)
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), ["qbittorrent"])
        self.assertEqual(self.metric("frey_vpn_clients_stranded"),
                         "frey_vpn_clients_stranded 0")
        self.assertEqual(
            self.metric('frey_vpn_netns_guard_state{state="repaired"}'),
            'frey_vpn_netns_guard_state{state="repaired"} 1')

    def test_only_the_drifted_clients_are_recreated(self):
        """A client already in the right namespace is working; restarting it
        would interrupt a download for nothing."""
        state = self.all_together()
        state["prowlarr"] = (201, "net:[2]")
        state["byparr"] = (202, "net:[2]")
        self.place(state)
        self.place(self.all_together(), target=self.after)
        self.run_guard()
        self.assertEqual(sorted(self.recreated()), ["byparr", "prowlarr"])

    def test_a_stopped_client_is_never_started(self):
        """frey-media-gate stops some of these on purpose when the van is
        off-grid; recreating one would start it behind the gate's back."""
        state = self.all_together()
        state["slskd"] = (0, None)
        self.place(state)
        self.run_guard()
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.metric("frey_vpn_clients_stranded"),
                         "frey_vpn_clients_stranded 0")

    def test_no_tunnel_running_is_never_a_repair(self):
        """A first install mid-deploy, or the stack deliberately down."""
        state = self.all_together()
        state["gluetun"] = (0, None)
        self.place(state)
        self.run_guard()
        self.assertEqual(self.recreated(), [])

    def test_a_held_lock_defers_rather_than_racing_the_riseup_helper(self):
        """frey-riseup-renew recreates these same services at the end of a
        tunnel rebuild. Two concurrent --force-recreate runs is the one way
        this guard could do harm, so a held lock means stand down."""
        state = self.all_together()
        state["qbittorrent"] = (200, "net:[2]")
        self.place(state)
        self.flock_rc.write_text("1")
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), [])
        self.assertEqual(
            self.metric('frey_vpn_netns_guard_state{state="deferred"}'),
            'frey_vpn_netns_guard_state{state="deferred"} 1')
        # Still reported as stranded: deferred is not repaired, and the metric
        # is what the alert reads.
        self.assertEqual(self.metric("frey_vpn_clients_stranded"),
                         "frey_vpn_clients_stranded 1")

    def test_a_failed_recreate_is_reported_and_retried(self):
        state = self.all_together()
        state["jackett"] = (203, "net:[2]")
        self.place(state)
        self.compose_rc.write_text("1")
        result = self.run_guard()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            self.metric('frey_vpn_netns_guard_state{state="failed"}'),
            'frey_vpn_netns_guard_state{state="failed"} 1')
        self.assertEqual(self.metric("frey_vpn_clients_stranded"),
                         "frey_vpn_clients_stranded 1")

    def test_a_repair_that_does_not_take_is_not_reported_as_success(self):
        """Compose exiting 0 is not evidence; the namespace is."""
        state = self.all_together()
        state["prowlarr"] = (201, "net:[2]")
        self.place(state)
        # No `after` table, so the drift survives the recreate.
        result = self.run_guard()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            self.metric('frey_vpn_netns_guard_state{state="failed"}'),
            'frey_vpn_netns_guard_state{state="failed"} 1')

    def test_the_repair_counter_survives_across_runs(self):
        state = self.all_together()
        state["qbittorrent"] = (200, "net:[2]")
        self.place(state)
        self.place(self.all_together(), target=self.after)
        self.run_guard()
        self.assertEqual(self.metric("frey_vpn_netns_guard_repairs_total"),
                         "frey_vpn_netns_guard_repairs_total 1")
        # A second, clean run must not lose the count.
        self.run_guard()
        self.assertEqual(self.metric("frey_vpn_netns_guard_repairs_total"),
                         "frey_vpn_netns_guard_repairs_total 1")

    def test_monitoring_switched_off_writes_no_metric_and_still_repairs(self):
        """The role must not create monitoring's directories for it."""
        self.textfile.rmdir()
        state = self.all_together()
        state["qbittorrent"] = (200, "net:[2]")
        self.place(state)
        self.place(self.all_together(), target=self.after)
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), ["qbittorrent"])
        self.assertIsNone(self.metric("frey_vpn_clients_stranded"))

    def test_the_run_does_not_silence_its_own_diagnostics(self):
        """Regression: `exec 9>LOCK 2>/dev/null` muted the whole run.

        `exec` with no command applies its redirections to the shell, so that
        suppression was permanent -- every later diagnostic vanished, and a
        `bash -x` trace stopped dead at that line while the script carried on
        working. A repair you cannot trace is a repair you cannot trust.
        """
        state = self.all_together()
        state["qbittorrent"] = (200, "net:[2]")
        self.place(state)
        self.place(self.all_together(), target=self.after)
        result = subprocess.run(["bash", "-x", str(self.script), "heal"],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        # Work that happens after the lock is taken must still be traceable.
        self.assertIn("emit_metrics", result.stderr)
        self.assertIn("rejoined the tunnel namespace", result.stderr)

    def test_status_reports_the_drift_without_changing_anything(self):
        state = self.all_together()
        state["byparr"] = (202, "net:[2]")
        self.place(state)
        result = self.run_guard("status")
        self.assertIn("stranded: byparr", result.stdout)
        self.assertEqual(self.recreated(), [])


if __name__ == "__main__":
    unittest.main()
