#!/usr/bin/env python3
"""Exercise the backfill gate, which exists to never ban an indexer.

The searching itself is trivial. What needs testing is the refusal: a search
issued into a degraded link does not merely fail, it stamps `disabledTill` at
failure + 24h on every indexer and each failed retry resets the full day. One
accidental search did that to all seven indexers on 2026-12-04. So every test
below that asserts "no command was issued" is guarding real damage.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Environment, FileSystemLoader

SERVICES = [
    {"name": "sonarr", "command": "EpisodeSearch", "payload_key": "episodeIds",
     "season_command": "SeasonSearch"},
    {"name": "radarr", "command": "MoviesSearch", "payload_key": "movieIds"},
]


class BackfillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fixtures = self.root / "fx"
        self.fixtures.mkdir()
        self.calls = self.root / "calls"
        self.state = self.root / "state"
        self.textfile = self.root / "frey" / "metrics" / "textfile"
        self.textfile.mkdir(parents=True)
        self.health = self.fixtures / "health"
        self.health.write_text("healthy")
        self.connectivity = self.fixtures / "connectivity"
        self.connectivity.write_text("full")
        self.metered = self.fixtures / "metered"
        self.metered.write_text("no")
        self.ping = self.fixtures / "ping"
        self.set_uplink(loss=0, rtt=40)
        self.dns = self.fixtures / "dns"
        self.dns.write_text("0")

        # Default world: healthy everything, a small backlog, empty queue.
        self.respond("prowlarr", "indexer", [
            {"id": 1, "enable": True, "indexerUrls": ["https://one.test/"]},
            {"id": 2, "enable": True, "indexerUrls": ["https://two.test/"]},
            {"id": 3, "enable": True, "indexerUrls": ["https://three.test/"]}])
        self.respond("prowlarr", "indexerstatus", [])
        for s in SERVICES:
            self.respond(s["name"], "health", [])
            self.set_wanted(s["name"], list(range(1, 21)))
            self.set_queue(s["name"], [])
            self.respond(s["name"], "blocklist", {"records": []})

        templates = Path(__file__).parents[1] / "templates"
        env = Environment(loader=FileSystemLoader(str(templates)))
        env.filters["bool"] = bool
        svc = {n: {"enabled": True, "port": p, "api_version": a} for n, p, a in
               [("sonarr", 8989, "v3"), ("radarr", 7878, "v3"),
                ("lidarr", 8686, "v1"), ("prowlarr", 9696, "v1")]}
        self.cfg = {
            "state_dir": str(self.state), "max_items_per_run": 3,
            "max_blocklist_releases_per_run": 2, "research_after_hours": 168,
            "blocklist_min_age_hours": 24, "max_active_torrents": 25,
            "max_stalled_ratio": 0.5, "max_packet_loss_pct": 10,
            "max_rtt_ms": 1500, "probe_target": "1.1.1.1", "backoff_hours": 6,
            "season_pack_threshold": 0.75,
            "services": SERVICES,
        }
        rendered = env.get_template("frey-media-backfill.py.j2").render(
            frey={"base_dir": str(self.root / "frey")},
            network_gateway={"upstream": {"interface": "wlan1"}},
            media_acquisition={"vpn": {"container_name": "gluetun"},
                               "services": svc, "backfill": self.cfg,
                               "uplink_gating": {"dns_probe_domain": "cloudflare.com"}})
        self.script = self.root / "frey-media-backfill"
        self.script.write_text(rendered)
        self.script.chmod(0o755)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "logger").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "nmcli").write_text(
            f'''#!/bin/sh
case "$*" in
  *CONNECTIVITY*) cat "{self.connectivity}" ;;
  *GENERAL.METERED*) printf 'GENERAL.METERED:'; cat "{self.metered}" ;;
esac
''')
        (bin_dir / "ping").write_text(f'#!/bin/sh\ncat "{self.ping}"\n')
        (bin_dir / "docker").write_text(f'''#!/bin/sh
exec python3 "{self.root / 'docker_stub.py'}" "$@"
''')
        for name in ("logger", "nmcli", "ping", "docker"):
            (bin_dir / name).chmod(0o755)
        # str(), not the Path: %r on a Path renders PosixPath(...), which is
        # not a name the stub's own namespace has.
        (self.root / "docker_stub.py").write_text(DOCKER_STUB % {
            "fixtures": str(self.fixtures), "calls": str(self.calls),
            "health": str(self.health), "dns": str(self.dns)})
        self.env = dict(os.environ)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"
        self.env["FREY_BACKFILL_STATE_DIR"] = str(self.state)
        self.env["FREY_BACKFILL_METRIC_DIR"] = str(self.textfile)

    # -- fixture helpers --------------------------------------------------

    @staticmethod
    def key(endpoint):
        return "".join(c if c.isalnum() else "_" for c in endpoint)

    def respond(self, service, endpoint, body):
        (self.fixtures / f"{service}__{self.key(endpoint)}.json").write_text(json.dumps(body))

    def set_wanted(self, service, ids, season=None, season_total=100):
        """Wanted episodes, and how complete their season is.

        By default each episode sits in a season of its own with 100 aired
        episodes, so the missing fraction stays far below the pack threshold
        and the per-episode path is exercised. Pass `season` to put them all
        in one season and `season_total` to control its completeness, which is
        what selects the season-pack path.
        """
        records = []
        seasons = {}
        for n, i in enumerate(ids):
            number = season if season is not None else n + 1
            records.append({"id": i, "seriesId": 1, "seasonNumber": number,
                            "episodeNumber": n + 1})
            seasons[number] = season_total
        self.respond(service, "wanted/missing",
                     {"totalRecords": len(records), "records": records})
        self.respond(service, "series", [{
            "id": 1, "title": "Test Show",
            "seasons": [{"seasonNumber": k,
                         "statistics": {"episodeCount": v, "totalEpisodeCount": v}}
                        for k, v in sorted(seasons.items())]}])

    def set_queue(self, service, ids, stalled=0, download_id=None):
        """One torrent per id by default; pass download_id to share one.

        Sharing it is how a season pack looks: many episode records, one
        actual download.
        """
        recs = []
        key = "episodeId" if service == "sonarr" else "movieId"
        for n, i in enumerate(ids):
            r = {key: i, "id": i, "downloadId": download_id or ("dl-%s" % i)}
            if n < stalled:
                r["trackedDownloadStatus"] = "warning"
            recs.append(r)
        self.respond(service, "queue", {"totalRecords": len(recs), "records": recs})

    def set_uplink(self, loss, rtt):
        self.ping.write_text(
            f"--- ping statistics ---\n10 packets transmitted, 9 received, "
            f"{loss}% packet loss, time 9000ms\n"
            f"rtt min/avg/max/mdev = 1.0/{rtt}/99.0/1.0 ms\n")

    # -- running ----------------------------------------------------------

    def run_backfill(self, verb="run"):
        return subprocess.run([str(self.script), verb], env=self.env,
                              capture_output=True, text=True)

    def commands(self):
        """Every search command POSTed, as (service, payload)."""
        if not self.calls.exists():
            return []
        out = []
        for line in self.calls.read_text().splitlines():
            service, body = line.split("\t", 1)
            out.append((service, json.loads(body)))
        return out

    def searches(self):
        """Every per-item search, as (service, [ids])."""
        return [(service, payload.get("episodeIds") or payload.get("movieIds") or [])
                for service, payload in self.commands()
                if payload.get("name") in ("EpisodeSearch", "MoviesSearch")]

    def season_searches(self):
        """Every season search, as (seriesId, seasonNumber)."""
        return [(p.get("seriesId"), p.get("seasonNumber"))
                for _, p in self.commands() if p.get("name") == "SeasonSearch"]

    def searched_ids(self, service=None):
        return [i for s, ids in self.searches() if service in (None, s) for i in ids]

    def blocked_reason(self):
        path = self.textfile / "media_backfill.prom"
        if not path.exists():
            return None
        for line in path.read_text().splitlines():
            if line.startswith("frey_backfill_blocked{") and line.endswith(" 1"):
                return line.split('"')[1]
        return None

    def metric(self, name):
        path = self.textfile / "media_backfill.prom"
        for line in path.read_text().splitlines():
            if line.startswith(name + " "):
                return int(line.split()[-1])
        return None

    # -- the refusals: each one is real damage prevented ------------------

    def test_a_lossy_uplink_blocks_every_search(self):
        """The 2026-12-04 ban. nmcli said `full` and generate_204 answered 204
        while the link sat at 33% loss, and one search cost a day of searches
        on all seven indexers."""
        self.set_uplink(loss=33, rtt=690)
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "quality")

    def test_a_pathologically_slow_uplink_blocks_every_search(self):
        self.set_uplink(loss=0, rtt=4000)
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "quality")

    def test_ordinary_jitter_does_not_block(self):
        """Measured 2026-12-07: a 55-114ms floor with 80-268ms of jitter gives
        averages up to 515ms, and a 400ms ceiling blocked 33 of 82 runs over
        48 hours at 0% loss -- the single biggest reason the backlog did not
        drain. An indexer request has a 15-100s timeout and does not care."""
        self.set_uplink(loss=0, rtt=620)
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)

    def test_loss_still_blocks_regardless_of_latency(self):
        """Loss is the gate that actually predicted the ban."""
        self.set_uplink(loss=33, rtt=120)
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "quality")

    def test_every_indexer_banned_blocks_every_search(self):
        """With nothing usable a search returns no results and stamps a fresh
        failure on each indexer, escalating every ban."""
        self.respond("prowlarr", "indexerstatus", [
            {"indexerId": 1, "disabledTill": "2026-12-06T09:44:50Z"},
            {"indexerId": 2, "disabledTill": "2026-12-06T09:44:50Z"},
            {"indexerId": 3, "disabledTill": "2026-12-06T09:44:50Z"}])
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "indexer-banned")

    def test_one_flaky_indexer_does_not_block_the_backlog(self):
        """Measured on the live system: Internet Archive alone kept failing
        DNS and earning short bans while six others were healthy. A search
        does not retry a disabled indexer -- that is what disabledTill is for
        -- so blocking on "any ban" would hold the backlog shut for nothing.
        """
        self.respond("prowlarr", "indexerstatus",
                     [{"indexerId": 1, "disabledTill": "2026-12-06T09:44:50Z"}])
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)
        # And that standing ban must not be read afterwards as "our searches
        # broke something", or one flaky tracker would keep it in backoff.
        state = json.loads((self.state / "state.json").read_text())
        self.assertEqual(state["failures"], 0)
        self.assertEqual(state["backoff_until"], 0)

    def test_a_captive_portal_blocks_every_search(self):
        """"portal" looks online and resolves nothing useful."""
        self.connectivity.write_text("portal")
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "uplink")

    def test_a_metered_uplink_blocks_every_search(self):
        self.metered.write_text("yes")
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "metered")

    def test_a_guessed_metered_verdict_does_not_block(self):
        """NetworkManager guesses "yes (guessed)" for almost every public
        network; treating that as fact would stop this running anywhere."""
        self.metered.write_text("yes (guessed)")
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)

    def test_broken_dns_in_the_tunnel_blocks_every_search(self):
        """The clients resolve through Gluetun, not frey-media-dns, so the
        host resolving perfectly says nothing. When this breaks, .NET raises
        SocketException(11) and every indexer earns an escalating ban."""
        self.dns.write_text("1")
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "dns")

    def test_a_silent_resolver_blocks_every_search(self):
        """No output at all is not a healthy resolver either."""
        self.dns.write_text("empty")
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "dns")

    def test_nxdomain_counts_as_a_working_resolver(self):
        """Real nslookup exits non-zero for NXDOMAIN, so a verdict read from
        the exit status would call a perfectly healthy resolver broken."""
        self.dns.write_text("0")
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)

    def test_the_dns_probe_cannot_be_answered_from_cache(self):
        """The whole point of the probe, and the two ways of getting it wrong.

        Measured 2026-12-05: `archive.org` resolved from cache while every
        fresh name timed out, and `x.invalid` returned NXDOMAIN locally
        without the resolver ever consulting its upstream. Only a random label
        under a real domain exercises the path a search actually takes.
        """
        self.run_backfill()
        self.run_backfill()
        probes = (self.fixtures / "dnsprobes").read_text().split()
        self.assertGreaterEqual(len(probes), 2)
        for name in probes:
            self.assertTrue(name.startswith("frey-dnsprobe-"), name)
            self.assertTrue(name.endswith(".cloudflare.com"), name)
            self.assertNotIn(".invalid", name)
        # A fresh label every run, or the second query answers from cache.
        self.assertNotEqual(probes[0], probes[1])

    def test_an_unhealthy_tunnel_blocks_every_search(self):
        self.health.write_text("unhealthy")
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "tunnel")

    def test_an_arr_reporting_nothing_can_search_blocks(self):
        """IndexerSearchCheck means every capable indexer is unusable."""
        self.respond("sonarr", "health", [{"source": "IndexerSearchCheck"}])
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "indexer-health")

    def test_rss_being_unavailable_does_not_block_a_search(self):
        """IndexerRssCheck means no indexer has RSS sync enabled - new
        releases will not be grabbed automatically. That is a different
        capability from search, and this only searches. Measured 2026-12-07:
        Sonarr reported it with six of seven indexers usable and searches
        working, and the backfill refused for nothing."""
        self.respond("sonarr", "health", [
            {"source": "IndexerRssCheck"},
            {"source": "IndexerLongTermStatusCheck"}])
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)

    def test_some_indexers_down_does_not_block(self):
        """The normal state of a public-tracker setup. Radarr was reporting
        IndexerLongTermStatusCheck for one tracker while six others worked;
        treating that as a blocker would never let the backlog drain."""
        self.respond("sonarr", "health", [
            {"source": "IndexerLongTermStatusCheck"},
            {"source": "IndexerStatusCheck"},
            {"source": "UpdateCheck"}])
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)

    def test_a_saturated_queue_blocks_every_search(self):
        """Piling work onto a struggling client turns downloads into
        Cleanuparr reaps, and reaps into a blocklist with nothing left."""
        self.set_queue("sonarr", list(range(100, 100 + 25)))
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "queue-full")

    def test_a_season_pack_does_not_look_like_a_full_queue(self):
        """The units error that held the whole backlog shut.

        An *arr queue is per EPISODE: measured 2026-12-05, Sonarr reported 111
        records for 14 torrents. Capping records at 60 meaning "60 downloads"
        was really stopping TV at about eight, with qBittorrent nearly idle.
        One season pack is ONE download however many episodes it covers.
        """
        self.set_queue("sonarr", list(range(100, 160)), download_id="dl-pack")
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)
        self.assertNotEqual(self.blocked_reason(), "queue-full")

    def test_a_mostly_stalled_queue_blocks_every_search(self):
        """Measured in torrents too: eight stalled torrents of ten is a client
        that cannot carry more, whatever the episode count says."""
        self.set_queue("sonarr", list(range(100, 110)), stalled=8)
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "queue-full")

    def test_a_ban_appearing_after_our_searches_triggers_backoff(self):
        """If indexers go down right after we searched, the gate judged the
        link wrong. Stop, rather than extending every ban by another day."""
        self.fixtures.joinpath("ban_after_post").write_text("1")
        first = self.run_backfill()
        self.assertEqual(first.returncode, 0)
        self.assertEqual(self.blocked_reason(), "indexer-banned")
        state = json.loads((self.state / "state.json").read_text())
        self.assertEqual(state["failures"], 1)
        self.assertGreater(state["backoff_until"], 0)
        # And the next run does nothing at all, even with a perfect link.
        self.fixtures.joinpath("ban_after_post").unlink()
        self.calls.unlink()
        self.run_backfill()
        self.assertEqual(self.searches(), [])
        self.assertEqual(self.blocked_reason(), "backoff")

    # -- the promise: everything requested eventually gets searched -------

    def test_searches_are_capped_per_run(self):
        self.set_wanted("sonarr", list(range(1, 201)))
        self.run_backfill()
        self.assertEqual(len(self.searched_ids()), 3)

    def test_a_mostly_missing_season_is_searched_as_one_pack(self):
        """The whole point. Measured 2026-12-07: 323 missing episodes spanned
        28 (series, season) groups, 24 of them at least 75% missing and most
        complete seasons. One SeasonSearch replaces up to 25 EpisodeSearches,
        which is 11x fewer indexer requests for the same backlog - and indexer
        requests are what has gone wrong in every incident here."""
        self.set_wanted("sonarr", list(range(1, 14)), season=3, season_total=13)
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.season_searches(), [(1, 3)])
        self.assertEqual(self.searches(), [], "no per-episode search for a pack")

    def test_a_nearly_complete_season_is_searched_per_episode(self):
        """Below the threshold a pack would re-download episodes already on
        disk, so only the stragglers are asked for."""
        self.set_wanted("sonarr", [41, 42], season=2, season_total=20)
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.season_searches(), [])
        self.assertEqual(sorted(self.searched_ids("sonarr")), [41, 42])

    def test_a_season_pack_costs_one_slot_not_one_per_episode(self):
        """Three whole seasons fit in a run that allows three items, and
        between them they cover every missing episode."""
        records, seasons = [], {}
        for season in (1, 2, 3):
            for n in range(10):
                records.append({"id": season * 100 + n, "seriesId": 1,
                                "seasonNumber": season, "episodeNumber": n + 1})
            seasons[season] = 10
        self.respond("sonarr", "wanted/missing",
                     {"totalRecords": len(records), "records": records})
        self.respond("sonarr", "series", [{
            "id": 1, "title": "Test Show",
            "seasons": [{"seasonNumber": k, "statistics": {"episodeCount": v}}
                        for k, v in seasons.items()]}])
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(sorted(self.season_searches()), [(1, 1), (1, 2), (1, 3)])

    def test_a_searched_season_is_not_searched_again_next_run(self):
        """The schedule is keyed on the season, not its episodes."""
        self.set_wanted("sonarr", list(range(1, 14)), season=3, season_total=13)
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(len(self.season_searches()), 1)
        self.calls.unlink()
        self.run_backfill()
        self.assertEqual(self.season_searches(), [])
        self.assertEqual(self.searches(), [])

    def test_episodes_already_downloading_do_not_justify_a_pack(self):
        """Most of the season is already coming, so asking for a pack would
        duplicate it. Only what is genuinely absent is searched."""
        self.set_wanted("sonarr", list(range(1, 14)), season=3, season_total=13)
        self.set_queue("sonarr", list(range(1, 12)))
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.season_searches(), [])
        self.assertEqual(sorted(self.searched_ids("sonarr")), [12, 13])

    def test_movies_are_never_grouped_into_seasons(self):
        """Radarr has no season_command: a movie has no season to group by."""
        self.set_wanted("sonarr", [])
        self.set_wanted("radarr", [50, 51])
        self.run_backfill()
        self.assertEqual(self.season_searches(), [])
        self.assertEqual(sorted(self.searched_ids("radarr")), [50, 51])

    def test_an_item_already_downloading_is_not_searched(self):
        """Or it grabs a second release for the same episode."""
        self.set_wanted("sonarr", [1, 2, 3])
        self.set_queue("sonarr", [1, 2, 3])
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.searched_ids(), [])

    def test_an_item_is_not_researched_inside_the_window(self):
        self.set_wanted("sonarr", [1, 2, 3])
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(sorted(self.searched_ids()), [1, 2, 3])
        self.calls.unlink()
        self.run_backfill()
        self.assertEqual(self.searched_ids(), [])

    def test_everything_eventually_gets_a_turn(self):
        """The whole point: Merlin's 65 episodes had never been searched once.
        Oldest-attempt-first means the backlog rotates instead of the first
        page being searched forever."""
        self.set_wanted("sonarr", list(range(1, 31)))
        self.set_wanted("radarr", [])
        for _ in range(10):
            self.run_backfill()
        self.assertEqual(sorted(self.searched_ids("sonarr")), list(range(1, 31)))

    def test_work_is_shared_across_apps(self):
        self.set_wanted("sonarr", [1, 2])
        self.set_wanted("radarr", [50, 51])
        self.run_backfill()
        self.assertEqual(sorted(self.searched_ids("sonarr")), [1, 2])
        self.assertEqual(self.searched_ids("radarr"), [50])

    def test_state_forgets_items_that_are_no_longer_wanted(self):
        """Or the file grows forever as the library does."""
        self.set_wanted("sonarr", [1, 2, 3])
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.set_wanted("sonarr", [2])
        self.run_backfill()
        state = json.loads((self.state / "state.json").read_text())
        self.assertEqual(list(state["last_search"]), ["sonarr:2"])

    # -- blocklist rehabilitation ----------------------------------------

    def test_old_blocklisted_releases_are_released(self):
        """They were stall victims, not bad releases: once every candidate for
        an episode is blocklisted it can never be grabbed again."""
        self.respond("sonarr", "blocklist", {"records": [
            {"id": 11, "date": "2020-01-01T00:00:00Z"},
            {"id": 12, "date": "2020-01-02T00:00:00Z"},
            {"id": 13, "date": "2020-01-03T00:00:00Z"}]})
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_blocklist_released_total"), 2)

    def test_recent_blocklisted_releases_are_left_alone(self):
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc)
        self.respond("sonarr", "blocklist", {"records": [
            {"id": 11, "date": now.strftime("%Y-%m-%dT%H:%M:%SZ")}]})
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_blocklist_released_total"), 0)

    def test_a_blocked_run_releases_nothing(self):
        self.set_uplink(loss=50, rtt=900)
        self.respond("sonarr", "blocklist", {"records": [
            {"id": 11, "date": "2020-01-01T00:00:00Z"}]})
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_blocklist_released_total"), 0)

    # -- reporting --------------------------------------------------------

    def test_status_changes_nothing(self):
        result = self.run_backfill("status")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.searches(), [])
        self.assertIn("wanted", result.stdout)
        self.assertFalse((self.state / "state.json").exists())

    def test_the_backlog_is_reported_as_a_metric(self):
        self.set_wanted("sonarr", [1, 2, 3, 4])
        self.set_queue("sonarr", [1])
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_wanted_items"), 4)
        self.assertEqual(self.metric("frey_backfill_wanted_not_queued"), 3)

    def test_the_counters_accumulate_across_runs(self):
        """They are declared as Prometheus counters, so they must never reset:
        a counter that drops to zero every run makes rate() and increase()
        produce nonsense."""
        self.set_wanted("sonarr", list(range(1, 51)))
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_searches_total"), 3)
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_searches_total"), 6)
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_searches_total"), 9)

    def test_status_does_not_advance_the_counters(self):
        """With items still due, so a status run that published metrics would
        visibly inflate them for searches it never issued."""
        self.set_wanted("sonarr", list(range(1, 51)))
        self.set_wanted("radarr", [])
        self.run_backfill()
        self.assertEqual(self.metric("frey_backfill_searches_total"), 3)
        result = self.run_backfill("status")
        self.assertIn("would search now", result.stdout)
        self.assertEqual(self.metric("frey_backfill_searches_total"), 3)
        self.assertEqual(len(self.searched_ids()), 3)

    def test_monitoring_switched_off_writes_no_metric(self):
        self.env["FREY_BACKFILL_METRIC_DIR"] = str(self.root / "absent")
        result = self.run_backfill()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(self.searched_ids()), 3)


DOCKER_STUB = r'''
import json, os, shutil, sys

FX = %(fixtures)r
CALLS = %(calls)r
HEALTH = %(health)r
DNS = %(dns)r
args = sys.argv[1:]

def key(endpoint):
    return "".join(c if c.isalnum() else "_" for c in endpoint)

if args[0] == "inspect":
    print(open(HEALTH).read().strip())
    sys.exit(0)

if args[0] == "exec":
    env, rest = {}, []
    i = 1
    while i < len(args):
        if args[i] == "-e":
            k, _, v = args[i + 1].partition("=")
            env[k] = v
            i += 2
        else:
            rest = args[i:]
            break
    service = rest[0]
    if len(rest) > 1 and rest[1] == "nslookup":
        with open(os.path.join(FX, "dnsprobes"), "a") as fh:
            fh.write(rest[2] + "\n")
        mode = open(DNS).read().strip()
        if mode == "0":
            # A resolver that completed the query. Real nslookup still exits
            # non-zero for NXDOMAIN, which is why the caller must read the
            # OUTPUT and not the exit status.
            print("** server can't find %%s: NXDOMAIN" %% rest[2])
        elif mode == "empty":
            pass
        else:
            print(";; connection timed out; no servers could be reached")
        sys.exit(1)
    endpoint = env.get("REQ_ENDPOINT", "")
    base = endpoint.split("?", 1)[0]
    if env.get("REQ_METHOD") == "POST":
        with open(CALLS, "a") as fh:
            fh.write("%%s\t%%s\n" %% (service, env.get("REQ_BODY", "{}")))
        if os.path.exists(os.path.join(FX, "ban_after_post")):
            with open(os.path.join(FX, "prowlarr__indexerstatus.json"), "w") as fh:
                json.dump([{"indexerId": 1, "disabledTill": "2026-12-06T00:00:00Z"}], fh)
        with open(os.path.join(FX, service + ".pending"), "w") as fh:
            fh.write("__post__")
        sys.exit(0)
    if env.get("REQ_METHOD") == "DELETE":
        with open(os.path.join(FX, service + ".pending"), "w") as fh:
            fh.write("__post__")
        sys.exit(0)
    path = os.path.join(FX, "%%s__%%s.json" %% (service, key(base)))
    if not os.path.exists(path):
        sys.exit(1)
    with open(os.path.join(FX, service + ".pending"), "w") as fh:
        fh.write(path)
    sys.exit(0)

if args[0] == "cp":
    source, dest = args[1], args[2]
    service = source.split(":", 1)[0]
    pending = os.path.join(FX, service + ".pending")
    if not os.path.exists(pending):
        sys.exit(1)
    target = open(pending).read().strip()
    if target == "__post__":
        with open(dest, "w") as fh:
            fh.write("{}")
        sys.exit(0)
    shutil.copy(target, dest)
    sys.exit(0)

sys.exit(1)
'''


class BackfillTransportTest(unittest.TestCase):
    """The request transport has to work for every service in the list.

    Chaptarr's image ships no curl - the same fact that forces
    `healthcheck_enabled: false` on it in the role's defaults - so a
    curl-only `docker exec` form exits 127 for that one service while working
    for every other *arr. Nothing reports it: app_request returns None, which
    this script already treats as "the app is not answering", so Chaptarr is
    skipped and the audiobook backlog is never searched. It was exactly that
    for the first hours after chaptarr was added to backfill.services.
    """

    def setUp(self):
        source = (Path(__file__).parents[1] / "templates"
                  / "frey-media-backfill.py.j2")
        self.source = source.read_text()

    def test_the_request_falls_back_to_wget(self):
        self.assertIn("command -v curl", self.source)
        self.assertIn("wget -q", self.source)

    def test_the_wget_branch_can_post(self):
        """Every search this script issues is a POST of a JSON command, so a
        GET-only fallback would skip Chaptarr just as silently."""
        self.assertIn("--post-data", self.source)

    def test_chaptarr_is_in_the_service_list(self):
        """Books are the worst case for RSS-only acquisition, not the mildest:
        a request is nearly always for a back catalogue title, and Chaptarr
        schedules no search of its own."""
        defaults = (Path(__file__).parents[1] / "defaults" / "main.yml").read_text()
        self.assertIn("- name: chaptarr", defaults)
        self.assertIn("command: BookSearch", defaults)
        self.assertIn("payload_key: bookIds", defaults)


if __name__ == "__main__":
    unittest.main()
