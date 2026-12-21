#!/usr/bin/env python3
"""Exercise the audiobook pipeline collector's logic.

The collector's value is entirely in the distinctions it draws, so those are
what is tested here rather than its ability to call docker: that a ban which
merely exists is different from a ban whose deadline keeps moving, that an
unreachable source is reported as absent rather than as zero, and that a
source it cannot reach marks the whole run unsuccessful instead of quietly
publishing a healthy-looking file.
"""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from jinja2 import Environment


def load_collector(state_dir):
    source = (Path(__file__).parents[1] / "templates"
              / "frey-audiobook-pipeline.py.j2")
    environment = Environment()
    # `to_json` is Ansible's, not Jinja's. Registered rather than avoided in
    # the template: quoting a path through to_json is what stops a directory
    # name with a quote in it producing a Python file that will not parse.
    environment.filters["to_json"] = json.dumps
    rendered = environment.from_string(source.read_text()).render(
        media={"data_dir": "/opt/frey/data"},
        frey={"base_dir": "/opt/frey"},
    )
    path = Path(state_dir) / "collector.py"
    path.write_text(rendered)
    spec = importlib.util.spec_from_file_location("collector", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE_DIR = Path(state_dir)
    return module


class AudiobookPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.collector = load_collector(self.tmp.name)

    # -- the ban distinction ----------------------------------------------

    def test_a_ban_that_merely_exists_is_not_an_escalation(self):
        """An indexer in backoff is the standing condition of a public-tracker
        setup - this system always has at least one dead tracker - so alerting
        on its existence would cry wolf forever."""
        statuses = [{"indexerId": 6, "disabledTill": "2026-12-09T01:44:44Z"}]
        current, escalated = self.collector.ban_escalations(statuses, {})
        self.assertEqual(escalated, 0)
        self.assertEqual(len(current), 1)
        # Seen again at the same deadline: still not an escalation.
        _, escalated = self.collector.ban_escalations(statuses, current)
        self.assertEqual(escalated, 0)

    def test_a_deadline_moving_further_out_is_an_escalation(self):
        """The 2026-12-08 fault. Prowlarr stamps disabledTill at failure+24h
        and every failed retry resets the whole day, so a deadline that keeps
        moving means something is retrying into a fault rather than waiting
        for it to clear. 1337x moved three times in five minutes."""
        first = [{"indexerId": 6, "disabledTill": "2026-12-09T01:40:00Z"}]
        later = [{"indexerId": 6, "disabledTill": "2026-12-09T01:44:44Z"}]
        previous, _ = self.collector.ban_escalations(first, {})
        _, escalated = self.collector.ban_escalations(later, previous)
        self.assertEqual(escalated, 1)

    def test_a_deadline_moving_closer_is_not_an_escalation(self):
        """Recovery must not read as a fault."""
        first = [{"indexerId": 6, "disabledTill": "2026-12-09T01:44:44Z"}]
        later = [{"indexerId": 6, "disabledTill": "2026-12-09T01:40:00Z"}]
        previous, _ = self.collector.ban_escalations(first, {})
        _, escalated = self.collector.ban_escalations(later, previous)
        self.assertEqual(escalated, 0)

    def test_servarr_timestamps_parse(self):
        """Servarr emits fractional seconds and a trailing Z, and
        fromisoformat only learned to accept that in 3.11."""
        for value in ("2026-12-09T01:44:44Z", "2026-12-09T01:44:44.123456Z",
                      "2026-12-09T01:44:44"):
            self.assertIsInstance(self.collector.parse_disabled_till(value), int,
                                 msg=value)
        for value in ("", None, "not a date", 17):
            self.assertIsNone(self.collector.parse_disabled_till(value),
                              msg=repr(value))

    def test_the_escalation_counter_survives_across_runs(self):
        self.collector.write_state({"6": 100}, 3)
        deadlines, total = self.collector.read_state()
        self.assertEqual(deadlines, {"6": 100})
        self.assertEqual(total, 3)

    def test_unreadable_state_is_an_empty_start_not_a_crash(self):
        (Path(self.tmp.name) / "ban-deadlines.json").write_text("{not json")
        deadlines, total = self.collector.read_state()
        self.assertEqual(deadlines, {})
        self.assertEqual(total, 0)

    # -- rendering ---------------------------------------------------------

    def test_an_unreachable_source_is_absent_rather_than_zero(self):
        """A zero would read as "nothing wrong". An absent series is what the
        alert's own `absent()` and the collector_success gauge are for -- and
        a blank Grafana panel for a metric that was never emitted raises no
        error anywhere, which is exactly how a broken collector hides."""
        text = self.collector.render({"timestamp": 1, "success": 0})
        self.assertIn("# TYPE frey_readmeabook_db_connections gauge", text)
        self.assertNotIn("\nfrey_readmeabook_db_connections ", text)
        self.assertIn("frey_audiobook_collector_success 0", text)

    def test_a_full_reading_emits_every_value(self):
        text = self.collector.render({
            "timestamp": 1796700000, "success": 1,
            "unwritable_dirs": 130, "import_unit_failed": 1,
            "indexers_banned": 2, "ban_escalations_total": 7,
            "authors_total": 8, "authors_unmonitored": 8, "wanted_missing": 0,
            "pool_limit": 20, "conns": 20, "conns_idle": 18,
            "errors_recent": 3,
            "statuses": {"failed": 32, "awaiting_search": 28},
        })
        for expected in ("frey_media_dirs_unwritable 130",
                         "frey_audiobook_import_unit_failed 1",
                         "frey_indexer_banned_count 2",
                         "frey_indexer_ban_escalations_total 7",
                         "frey_chaptarr_authors_unmonitored 8",
                         "frey_chaptarr_wanted_missing 0",
                         "frey_readmeabook_db_pool_limit 20",
                         "frey_readmeabook_db_connections_idle 18",
                         "frey_readmeabook_request_errors_recent 3",
                         'frey_readmeabook_requests{status="failed"} 32',
                         'frey_readmeabook_requests{status="awaiting_search"} 28'):
            self.assertIn(expected, text)

    def test_a_status_name_cannot_break_the_exposition_format(self):
        """Status values come from the app's own enum today, but they are
        app-supplied strings landing in a label value."""
        text = self.collector.render({
            "timestamp": 1, "success": 1,
            "statuses": {'we"ird\nname': 1},
        })
        for line in text.splitlines():
            self.assertEqual(line.count('"') % 2, 0, msg=line)
        self.assertNotIn('we"ird', text)

    def test_every_series_declares_help_and_type(self):
        """A series without them is unreadable in Grafana's picker and gets
        skipped when someone builds a panel."""
        text = self.collector.render({"timestamp": 1, "success": 1,
                                      "unwritable_dirs": 0})
        names = {line.split()[0] for line in text.splitlines()
                 if line and not line.startswith("#")}
        for name in names:
            base = name.split("{")[0]
            self.assertIn("# HELP %s " % base, text)
            self.assertIn("# TYPE %s " % base, text)

    def test_the_recent_error_window_is_an_hour(self):
        """The distinction the collector exists to draw: on 2026-12-08 two of
        four errors on screen were six days old. If this window silently grew
        to cover everything, the metric would stop being the thing that
        separates live faults from stale text."""
        self.assertEqual(self.collector.RECENT_SECONDS, 3600)
        self.assertIn("interval '3600 seconds'", self.collector.READMEABOOK_SQL)

    # -- the transport ----------------------------------------------------

    def _run_http_script(self, clients):
        """Run HTTP_SCRIPT with only `clients` on PATH, and report what it used.

        Stubs for sed, curl and wget are written into a scratch bin; whichever
        the script picks appends its own name to a log. `command -v` is a shell
        builtin, so it answers from this PATH exactly as it would in the
        container.
        """
        import subprocess
        root = Path(self.tmp.name) / ("bin-" + "-".join(clients) or "bin-none")
        root.mkdir(parents=True, exist_ok=True)
        log = root / "used"
        config = root / "config.xml"
        config.write_text("<Config><ApiKey>deadbeef</ApiKey></Config>\n")
        # sed is always present; it is how the key is read.
        (root / "sed").write_text('#!/bin/sh\nexec /usr/bin/sed "$@"\n')
        for client in clients:
            # Each stub records that it ran and writes the response file the
            # real one would, so a pass cannot come from a missing file alone.
            (root / client).write_text(
                '#!/bin/sh\n'
                'echo %s >> "%s"\n'
                'printf "[]" > "$REQ_OUT"\n' % (client, log))
        for path in root.iterdir():
            if path.name not in ("used", "config.xml"):
                path.chmod(0o755)
        env = {
            "PATH": str(root),
            "REQ_PORT": "8789", "REQ_API": "v1", "REQ_EP": "author",
            "REQ_OUT": str(root / "out.json"),
        }
        # The script reads /config/config.xml by absolute path, so run it with
        # the scratch dir standing in via a tiny rewrite - the branch under
        # test is the client choice, not the path.
        script = self.collector.HTTP_SCRIPT.replace(
            "/config/config.xml", str(config))
        # /bin/sh by absolute path: PATH holds only the stubs, so that the
        # script's own `command -v curl` sees exactly what a container with or
        # without curl would see.
        subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True,
                       text=True, timeout=30)
        return log.read_text().split() if log.exists() else []

    def test_curl_is_used_when_the_image_has_it(self):
        self.assertEqual(self._run_http_script(["curl", "wget"]), ["curl"])

    def test_wget_is_used_when_the_image_has_no_curl(self):
        """Chaptarr's image ships no curl - the same fact that forces
        `healthcheck_enabled: false` on it - so a curl-only form exits 127 for
        the one service this collector most needs to read. It failed silently:
        arr_json returns None, the series never appear, and collector_success
        stayed at 1. Chaptarr has GNU wget 1.21.4."""
        self.assertEqual(self._run_http_script(["wget"]), ["wget"])

    def test_an_unreadable_chaptarr_marks_the_run_unsuccessful(self):
        """The regression that hid the above. A source that is up but cannot
        be read has to fail the run, the way prowlarr and readmeabook do -
        otherwise the metrics file looks healthy with the series simply
        absent, which is the exact failure mode this collector exists to end."""
        source = (Path(__file__).parents[1] / "templates"
                  / "frey-audiobook-pipeline.py.j2").read_text()
        # Asserted on the source because collect() drives docker; what matters
        # is that the empty-facts case is not silently merged.
        self.assertIn("if not facts:", source)
        self.assertIn('metrics["success"] = 0', source)

    def test_the_sql_is_passed_on_stdin_shaped_for_minus_f(self):
        """`psql -c '...'` cannot survive ssh -> sh -c -> psql: a quoted SQL
        literal closes the shell string and `$$` is the shell's pid. It
        surfaces as the caller's error, never as a quoting error."""
        self.assertNotIn("psql -c", self.collector.READMEABOOK_SQL)
        self.assertTrue(self.collector.READMEABOOK_SQL.strip().endswith(";"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
