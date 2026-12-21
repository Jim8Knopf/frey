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
        # A fake /proc and /sys/fs/cgroup for the solver arm, which reads
        # pids.current and pids.max out of Byparr's cgroup. The path is
        # derived from /proc/<pid>/cgroup exactly as on the real host, so the
        # derivation itself is under test and not stubbed around.
        self.sysroot = self.root / "sysroot"
        self.cgroup = self.sysroot / "sys" / "fs" / "cgroup" / "byparr.scope"
        self.cgroup.mkdir(parents=True)
        proc = self.sysroot / "proc" / "900"
        proc.mkdir(parents=True)
        (proc / "cgroup").write_text("0::/byparr.scope\n")
        self.set_solver_pids(5, 1024)
        # Byparr's Docker health, and whether it is running at all.
        self.solver_health = self.root / "solver_health"
        self.solver_health.write_text("healthy")
        self.solver_running = self.root / "solver_running"
        self.solver_running.write_text("true")

        source = Path(__file__).parents[1] / "templates" / "frey-vpn-netns-guard.sh.j2"
        rendered = Template(source.read_text()).render(
            frey={"base_dir": str(self.base)},
            media_acquisition={
                "stack_dir": str(self.root / "stack"),
                "vpn": {"container_name": "gluetun"},
                "netns_guard": {"lock_file": str(self.root / "lock"),
                                "solver_pids_pct": 80},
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
  inspect)
    case "$*" in
      # The namespace arm inspects every container at once, and that call
      # mentions byparr too - so it has to win before the single-container
      # solver shapes below. Gluetun is only ever in the multi-container one.
      *gluetun*) cat "{self.inspect_out}" ;;
      *Health*byparr*) cat "{self.solver_health}" ;;
      *Running*byparr*) cat "{self.solver_running}" ;;
      *.State.Pid*byparr*) printf 900 ;;
      *) cat "{self.inspect_out}" ;;
    esac ;;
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
        self.env["FREY_NETNS_GUARD_SYSROOT"] = str(self.sysroot)

    def set_solver_pids(self, current, maximum):
        (self.cgroup / "pids.current").write_text("%s\n" % current)
        (self.cgroup / "pids.max").write_text("%s\n" % maximum)

    def set_solver_memory(self, percent, maximum=2 * 1024**3):
        """Place the solver's memory cgroup at `percent` of `maximum`.

        maximum=None writes the literal string `max`, which is what an
        uncapped cgroup really reads and which no percentage applies to.
        """
        if maximum is None:
            (self.cgroup / "memory.max").write_text("max\n")
            (self.cgroup / "memory.current").write_text("%s\n" % (2 * 1024**3))
            return
        (self.cgroup / "memory.max").write_text("%s\n" % maximum)
        (self.cgroup / "memory.current").write_text(
            "%s\n" % (maximum * percent // 100))

    def streak(self):
        path = self.state / "solver-at-ceiling"
        return int(path.read_text().strip()) if path.exists() else 0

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

    # -- the solver arm ---------------------------------------------------

    def test_a_solver_at_its_pid_ceiling_is_recreated(self):
        """The 2026-12-08 fault: Byparr leaked browsers until Firefox could
        not fork.

        Measured after sixteen hours up: pids.current 462 of 512, and
        `pids.events` reporting `max 138` - a hundred and thirty-eight refused
        forks. Firefox logs `thread creation failed ... EAGAIN`, then
        `Compositor thread not started`, then dies with SIGSEGV. Nothing
        reports it: the container stays `Up`, Traefik never sees it
        (traefik.enable=false), and the only symptom is 1337x failing every
        check and being re-banned for 24 hours on each retry.
        """
        self.place(self.all_together())
        self.set_solver_pids(900, 1024)
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), ["byparr"])
        self.assertEqual(self.metric("frey_solver_wedged"),
                         "frey_solver_wedged 1")
        self.assertEqual(self.metric("frey_solver_repairs_total"),
                         "frey_solver_repairs_total 1")

    def test_an_unhealthy_solver_is_recreated(self):
        """The second detector, for a wedge that is not about pids: /docs
        answers in milliseconds, so it only times out when the container is
        genuinely thrashing."""
        self.place(self.all_together())
        self.solver_health.write_text("unhealthy")
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), ["byparr"])

    def test_a_healthy_solver_is_left_alone(self):
        """The timer runs every minute, and recreating the solver mid-solve
        throws away a browser challenge that takes 52-66s to win."""
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.run_guard()
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.metric("frey_solver_wedged"),
                         "frey_solver_wedged 0")

    def test_a_solver_just_below_the_threshold_is_left_alone(self):
        """80% of the limit, not "a lot": a busy solver running several
        browsers must not be mistaken for a leaking one."""
        self.place(self.all_together())
        self.set_solver_pids(818, 1024)   # 79%
        self.run_guard()
        self.assertEqual(self.recreated(), [])
        self.set_solver_pids(820, 1024)   # 80%
        self.run_guard()
        self.assertEqual(self.recreated(), ["byparr"])

    def test_an_unlimited_pid_cgroup_is_not_read_as_wedged(self):
        """`pids.max` reads the literal string `max` when uncapped, and no
        percentage applies to that."""
        self.place(self.all_together())
        self.set_solver_pids(9000, "max")
        self.run_guard()
        self.assertEqual(self.recreated(), [])

    # -- the solver's memory arm ------------------------------------------
    #
    # The same leak seen through memory rather than pids. A cap does not kill:
    # measured 2026-12-08 Byparr held 99.5% of its 2 GiB with 103,589 reclaim
    # events and `oom_kill 0`, so nothing restarted it and it starved in place
    # for seventeen hours while the HOST paid - zram swap full, page cache
    # evicted, ~230 MB/s of refaults, 70% iowait, and video that would not
    # play.
    #
    # The negative cases below matter more than the positive one. Byparr is
    # EXPECTED to reach for its extra GiB mid-solve, and a solve takes 52-66s;
    # recreating it then drops that solve, which fails an indexer test and
    # earns a 24-hour ban.

    def test_one_sample_at_the_memory_ceiling_does_not_recreate(self):
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(99)
        self.run_guard()
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.streak(), 1)

    def test_memory_at_the_ceiling_recreates_only_after_three_checks(self):
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(99)
        self.run_guard()
        self.run_guard()
        self.assertEqual(self.recreated(), [], "recreated before the third check")
        self.run_guard()
        self.assertEqual(self.recreated(), ["byparr"])
        self.assertEqual(self.metric("frey_solver_wedged"),
                         "frey_solver_wedged 1")
        self.assertEqual(self.metric("frey_solver_repairs_total"),
                         "frey_solver_repairs_total 1")

    def test_the_streak_resets_when_memory_falls_back(self):
        """Two checks at the ceiling then one below must not leave the guard
        one check away from a recreate forever."""
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(99)
        self.run_guard()
        self.run_guard()
        self.assertEqual(self.streak(), 2)
        self.set_solver_memory(40)
        self.run_guard()
        self.assertEqual(self.streak(), 0)
        self.run_guard()
        self.run_guard()
        self.assertEqual(self.recreated(), [])

    def test_the_streak_is_cleared_after_a_recreate(self):
        """A fresh container starts from nothing, so the streak must not carry
        over and re-trigger on the very next firing."""
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(99)
        for _ in range(3):
            self.run_guard()
        self.assertEqual(self.recreated(), ["byparr"])
        self.assertEqual(self.streak(), 0)

    def test_status_never_advances_the_streak(self):
        """`status` must change nothing. Were it to advance the streak,
        running it in a loop would manufacture a recreate the host never
        needed - and that recreate drops a solve in flight."""
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(99)
        for _ in range(6):
            self.run_guard("status")
        self.assertEqual(self.streak(), 0)
        self.assertEqual(self.recreated(), [])

    def test_an_unlimited_memory_cgroup_is_not_read_as_wedged(self):
        """`memory.max` reads the literal string `max` when uncapped, and no
        percentage applies to that."""
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(99, maximum=None)
        for _ in range(4):
            self.run_guard()
        self.assertEqual(self.recreated(), [])

    def test_memory_below_the_threshold_never_trips(self):
        self.place(self.all_together())
        self.set_solver_pids(5, 1024)
        self.set_solver_memory(80)
        for _ in range(5):
            self.run_guard()
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.streak(), 0)

    def test_a_stopped_solver_is_never_started(self):
        """frey-media-gate stops parts of this stack on purpose when the van
        is off-grid. Starting one behind the gate's back is the one harm this
        script must not do."""
        self.place(self.all_together())
        self.solver_running.write_text("false")
        self.solver_health.write_text("unhealthy")
        self.run_guard()
        self.assertEqual(self.recreated(), [])

    def test_a_wedged_solver_defers_to_the_riseup_helper(self):
        """Two concurrent `compose up --force-recreate` runs against one
        service is the only way this guard could do harm, which is why it
        shares the helper's lock."""
        self.place(self.all_together())
        self.set_solver_pids(900, 1024)
        self.flock_rc.write_text("1")
        result = self.run_guard()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.recreated(), [])
        # Still reported wedged: deferred is not repaired, and the metric is
        # what the alert reads.
        self.assertEqual(self.metric("frey_solver_wedged"),
                         "frey_solver_wedged 1")
        self.assertEqual(self.metric("frey_solver_repairs_total"),
                         "frey_solver_repairs_total 0")

    def test_one_lock_covers_both_arms_of_a_single_run(self):
        """`exec 9>` applies to THIS shell, so opening it a second time would
        replace the descriptor and drop the flock already held - leaving the
        namespace repair running unlocked while the solver arm believed it was
        protected. Asserted on the trace, because the lock being taken once is
        the property, and nothing it produces is otherwise observable.
        """
        state = self.all_together()
        state["qbittorrent"] = (200, "net:[2]")
        self.place(state)
        # Deliberately no `after` state: the namespace arm must still see
        # qbittorrent adrift once the solver arm has run, so that both arms
        # reach take_lock in the same run. (It therefore reports failure at
        # the end, which is honest - the stub never moves qbittorrent.)
        self.set_solver_pids(900, 1024)
        result = subprocess.run(["bash", "-x", str(self.script), "heal"],
                                env=self.env, capture_output=True, text=True)
        # Both arms ran and both recreated.
        self.assertEqual(sorted(self.recreated()), ["byparr", "qbittorrent"])
        # Both asked for the lock...
        self.assertEqual(result.stderr.count("+ take_lock"), 2)
        # ...and it was opened, and flocked, exactly once between them.
        # xtrace prints `exec` without its redirection, hence the bare form.
        self.assertEqual(result.stderr.count("+ exec\n"), 1)
        self.assertEqual(result.stderr.count("+ flock -n 9"), 1)

    def test_status_reports_the_solver(self):
        self.place(self.all_together())
        self.set_solver_pids(900, 1024)
        result = self.run_guard("status")
        self.assertEqual(result.returncode, 0)
        self.assertIn("WEDGED", result.stdout)
        self.assertEqual(self.recreated(), [])

    def test_status_reports_the_drift_without_changing_anything(self):
        state = self.all_together()
        state["byparr"] = (202, "net:[2]")
        self.place(state)
        result = self.run_guard("status")
        self.assertIn("stranded: byparr", result.stdout)
        self.assertEqual(self.recreated(), [])


if __name__ == "__main__":
    unittest.main()
