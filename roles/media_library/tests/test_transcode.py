#!/usr/bin/env python3
"""Exercise frey-transcode, with the refusal paths treated as the point.

This tool deletes a 22 GB original once it believes the replacement is good,
so the interesting tests are the ones where it must NOT do that: a truncated
encode, an output that is the wrong codec or has no audio, a Radarr that will
not accept the unmonitor, and a leftover file from a previous crash.

`docker` is stubbed by a scenario file: it answers ffprobe with whatever JSON
the test declares for that path, pretends to encode by writing an output whose
next probe is also declared, and serves Radarr's API from the same scenario.
That lets the whole decide-encode-verify-swap sequence run against real files
on disk without any container, codec or 22 GB anywhere.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from jinja2 import Environment, FileSystemLoader

TEMPLATES = Path(__file__).parents[1] / "templates"


def _bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("yes", "true", "1", "on")
    return bool(value)


def probe_json(duration=6000.0, bitrate=20_000_000, vcodec="h264",
               height=1080, channels=6, comment=None, audio=True):
    streams = [{"codec_type": "video", "codec_name": vcodec, "height": height}]
    if audio:
        streams.append({"codec_type": "audio", "codec_name": "truehd",
                        "channels": channels})
    fmt = {"duration": str(duration), "bit_rate": str(bitrate)}
    if comment:
        fmt["tags"] = {"COMMENT": comment}
    return {"format": fmt, "streams": streams}


DOCKER_STUB = r'''#!/usr/bin/env python3
import json, os, shutil, sys

scenario = json.load(open(os.environ["SCENARIO"]))
argv = sys.argv[1:]

def log(entry):
    path = os.environ["CALLS"]
    calls = json.load(open(path)) if os.path.exists(path) else []
    calls.append(entry)
    json.dump(calls, open(path, "w"))

# docker inspect -f ... <container>
if argv[0] == "inspect":
    name = argv[-1]
    if name == "jellyfin":
        print("true" if scenario.get("jellyfin_running", True) else "false")
        sys.exit(0)
    print("true"); sys.exit(0)

# docker cp jellyfin:/tmp/x.json <local>
if argv[0] == "cp":
    src, dst = argv[1], argv[2]
    inner = src.split(":", 1)[1]
    staged = scenario["staged"].get(inner)
    if not staged or not os.path.exists(staged):
        sys.exit(1)
    shutil.copyfile(staged, dst)
    sys.exit(0)

if argv[0] == "exec":
    rest = [a for a in argv[1:] if not a.startswith("-")]
    container = rest[0]

    if container == "jellyfin" and "ps" in rest:
        print(scenario.get("ps_output", "PID"))
        sys.exit(0)

    joined = " ".join(argv)

    if "ffprobe" in joined:
        # -o <out> <path>
        out = argv[argv.index("-o") + 1]
        target = argv[-1]
        info = scenario["probes"].get(target)
        if info is None:
            sys.exit(1)
        local = os.path.join(os.environ["STAGE"], "probe_out.json")
        json.dump(info, open(local, "w"))
        scenario.setdefault("staged", {})[out] = local
        json.dump(scenario, open(os.environ["SCENARIO"], "w"))
        sys.exit(0)

    if "ffmpeg" in joined:
        dst = argv[-1]
        log({"ffmpeg": dst, "nice": "nice" in argv, "args": joined})
        mode = scenario.get("ffmpeg", "ok")
        if mode == "fail":
            sys.stderr.write("x264 exploded\n")
            sys.exit(1)
        mounts = scenario["container_to_host"]
        local = None
        for cprefix in sorted(mounts, key=len, reverse=True):
            if dst.startswith(cprefix):
                local = mounts[cprefix] + dst[len(cprefix):]
                break
        if local is None:
            sys.stderr.write("no mount maps %s\n" % dst)
            sys.exit(1)
        with open(local, "wb") as fh:
            fh.write(b"\0" * scenario.get("output_bytes", 4096))
        # The output's own probe, declared by the test.
        scenario["probes"][dst] = scenario["output_probe"]
        json.dump(scenario, open(os.environ["SCENARIO"], "w"))
        sys.exit(0)

    if container == "radarr":
        method = argv[argv.index("-X") + 1] if "-X" in argv else "GET"
        url = argv[-1]
        body = sys.stdin.read() if "-i" in argv else ""
        log({"radarr": method + " " + url, "body": body[:80]})
        if method == "GET" and url.endswith("/api/v3/movie"):
            print(json.dumps(scenario.get("radarr_movies", [])))
            sys.exit(0)
        if method == "PUT":
            if not scenario.get("radarr_put_ok", True):
                sys.exit(22)
            scenario["radarr_unmonitored"] = True
            json.dump(scenario, open(os.environ["SCENARIO"], "w"))
            print("{}")
            sys.exit(0)
        if method == "GET":
            mon = not scenario.get("radarr_unmonitored", False)
            print(json.dumps({"id": 5, "monitored": mon}))
            sys.exit(0)
        if method == "POST":
            print("{}")
            sys.exit(0)
    sys.exit(0)
sys.exit(0)
'''


class TranscodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "data" / "media"
        self.movies = self.media / "movies"
        self.movies.mkdir(parents=True)
        self.state = self.root / "state"
        self.state.mkdir()
        self.metrics = self.root / "metrics"
        self.metrics.mkdir()
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.staging = self.root / "appdata" / "jellyfin" / "transcodes"
        self.staging.mkdir(parents=True)
        self.scenario_path = self.root / "scenario.json"
        self.calls_path = self.root / "calls.json"
        self.thermal = self.root / "temp"
        self.thermal.write_text("45000\n")

        env = Environment(loader=FileSystemLoader(str(TEMPLATES)),
                          keep_trailing_newline=True)
        env.filters["to_json"] = json.dumps
        env.filters["bool"] = _bool
        rendered = env.get_template("frey-transcode.py.j2").render(
            frey={"base_dir": str(self.root)},
            media={"data_dir": str(self.root / "data"),
                   "user": {"uid": os.getuid(), "gid": os.getgid()}},
            media_secrets={"radarr": "testkey"},
            media_library={"services": {"jellyfin": {
                "transcode_dir": str(self.staging)}},
                "transcode": {
                "enabled": True, "timer_enabled": False,
                "timer_interval": "daily", "roots": ["movies"],
                "reject_codecs": ["vc1"], "max_bitrate_mbps": 15,
                "max_height": 1080, "min_size_mb": 1,
                "preset": "veryfast", "crf": 20, "max_output_mbps": 6,
                "threads": 2, "nice": 19,
                "audio_codec": "aac", "audio_bitrate": "384k",
                "audio_max_channels": 6, "copy_subtitles": True,
                # Neutralised so the tests measure the tool's decisions, not
                # the machine they happen to run on.
                "max_load": 9999, "max_temp_c": 999, "min_free_gb": 0,
                "max_per_run": 1, "duration_tolerance_s": 2,
                "unmonitor_in_radarr": True,
                "state_dir": str(self.state),
                "lock_file": str(self.root / "lock"),
                "env_file": str(self.root / "transcode.env"),
            }},
        )
        self.script = self.root / "frey-transcode"
        self.script.write_text(rendered)
        self.script.chmod(0o755)

        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "docker").write_text(DOCKER_STUB)
        (bindir / "docker").chmod(0o755)
        (bindir / "logger").write_text("#!/bin/sh\nexit 0\n")
        (bindir / "logger").chmod(0o755)

        self.env = dict(os.environ)
        self.env.update({
            "PATH": f"{bindir}:{self.env['PATH']}",
            "SCENARIO": str(self.scenario_path),
            "CALLS": str(self.calls_path),
            "STAGE": str(self.stage),
            "FREY_TRANSCODE_STATE_DIR": str(self.state),
            "FREY_TRANSCODE_MEDIA_DIR": str(self.media),
            "FREY_TRANSCODE_METRIC_DIR": str(self.metrics),
            "FREY_TRANSCODE_THERMAL": str(self.thermal),
            "FREY_RADARR_API_KEY": "testkey",
        })

    # -- scenario helpers -------------------------------------------------

    def add_film(self, name, size_mb=50, **probe_kwargs):
        folder = self.movies / Path(name).stem
        folder.mkdir(exist_ok=True)
        path = folder / name
        with open(path, "wb") as fh:
            fh.write(b"\0" * (size_mb * 1024 * 1024))
        return path, probe_json(**probe_kwargs)

    def write_scenario(self, films, output_probe=None, **extra):
        probes = {}
        for path, info in films:
            probes[self.container(path)] = info
        scenario = {
            "probes": probes,
            "output_probe": output_probe or probe_json(
                duration=6000.0, bitrate=4_400_000, vcodec="h264"),
            # Both of jellyfin's real mounts: the library read-only, and the
            # staging directory read-write. The encode must land in the
            # second, because ffmpeg cannot write into the first.
            "container_to_host": {
                "/data/media": str(self.media),
                "/transcodes": str(self.staging),
            },
            "radarr_movies": [{
                "id": 5, "title": "A Film", "monitored": True,
                "movieFile": {"relativePath": films[0][0].name,
                              "path": "/movies/" + films[0][0].name},
            }] if films else [],
            "output_bytes": 4 * 1024 * 1024,
        }
        scenario.update(extra)
        self.scenario_path.write_text(json.dumps(scenario))

    def container(self, path):
        return "/data/media/" + str(Path(path).relative_to(self.media))

    def run_tool(self, *args):
        # DEVNULL, not inherited: the tool execs a stubbed `docker`, and an
        # inherited stdin that never reaches EOF makes any stub that reads it
        # hang the suite.
        return subprocess.run([str(self.script), *args], env=self.env,
                              stdin=subprocess.DEVNULL,
                              capture_output=True, text=True)

    def calls(self):
        if not self.calls_path.exists():
            return []
        return json.loads(self.calls_path.read_text())

    def encodes(self):
        return [c for c in self.calls() if "ffmpeg" in c]

    # -- the candidate rule ----------------------------------------------

    def test_a_normal_file_is_not_a_candidate(self):
        film = self.add_film("Fine.mkv", bitrate=8_000_000, vcodec="h264")
        self.write_scenario([film])
        out = self.run_tool("status").stdout
        self.assertIn("no candidates", out)

    def test_vc1_is_a_candidate_at_any_bitrate(self):
        """VC-1 cannot be played here however small the file is, so the codec
        rule must not depend on the bitrate rule."""
        film = self.add_film("Old.mkv", bitrate=3_000_000, vcodec="vc1")
        self.write_scenario([film])
        out = self.run_tool("status").stdout
        self.assertIn("cannot be played here", out)

    def test_a_high_bitrate_h264_file_is_a_candidate(self):
        film = self.add_film("Huge.mkv", bitrate=37_700_000, vcodec="h264")
        self.write_scenario([film])
        self.assertIn("above the 15 Mbps", self.run_tool("status").stdout)

    def test_4k_is_left_alone(self):
        film = self.add_film("UHD.mkv", bitrate=40_000_000, height=2160)
        self.write_scenario([film])
        self.assertIn("no candidates", self.run_tool("status").stdout)

    def test_a_file_we_already_made_is_never_reconverted(self):
        """Without this the tool would re-encode its own output forever."""
        film = self.add_film("Done.mkv", bitrate=20_000_000,
                             comment="frey-transcode 2026-12-08")
        self.write_scenario([film])
        self.assertIn("no candidates", self.run_tool("status").stdout)

    # -- the refusals ----------------------------------------------------

    def test_a_leftover_from_a_crash_blocks_that_title(self):
        film = self.add_film("Crashed.mkv", bitrate=20_000_000)
        (film[0].parent / (film[0].name + ".frey-old")).write_text("x")
        self.write_scenario([film])
        self.run_tool("run")
        self.assertEqual(self.encodes(), [], "encoded despite a leftover file")
        self.assertTrue(film[0].exists())

    def test_radarr_refusing_the_unmonitor_stops_the_encode(self):
        """The encode is 2-3 hours. Starting one we cannot finish safely means
        a file below cutoff on a monitored movie, which is one RSS run away
        from re-downloading the 28 GB original over a metered uplink."""
        film = self.add_film("Tracked.mkv", bitrate=20_000_000)
        self.write_scenario([film], radarr_put_ok=False)
        self.run_tool("run")
        self.assertEqual(self.encodes(), [], "encoded without unmonitoring")
        self.assertTrue(film[0].exists())
        self.assertIn("REFUSED", self.run_tool("run").stdout)

    def test_a_truncated_encode_is_never_swapped_in(self):
        film = self.add_film("Trunc.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film],
            output_probe=probe_json(duration=120.0, bitrate=4_400_000))
        before = film[0].stat().st_size
        out = self.run_tool("run").stdout
        self.assertIn("truncated encode", out)
        self.assertTrue(film[0].exists())
        self.assertEqual(film[0].stat().st_size, before)
        self.assertFalse((film[0].parent / (film[0].name + ".frey.part")).exists())

    def test_an_output_of_the_wrong_codec_is_never_swapped_in(self):
        film = self.add_film("Wrong.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film],
            output_probe=probe_json(duration=6000.0, vcodec="mpeg2video"))
        out = self.run_tool("run").stdout
        self.assertIn("expected h264", out)
        self.assertTrue(film[0].exists())

    def test_an_output_with_no_audio_is_never_swapped_in(self):
        film = self.add_film("Silent.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film], output_probe=probe_json(duration=6000.0, audio=False))
        out = self.run_tool("run").stdout
        self.assertIn("no audio", out)
        self.assertTrue(film[0].exists())

    def test_a_failed_encode_leaves_nothing_behind(self):
        film = self.add_film("Boom.mkv", bitrate=20_000_000)
        self.write_scenario([film], ffmpeg="fail")
        self.run_tool("run")
        self.assertTrue(film[0].exists())
        self.assertFalse((film[0].parent / (film[0].name + ".frey.part")).exists())

    # -- gates -----------------------------------------------------------

    def test_someone_watching_defers_the_encode(self):
        film = self.add_film("Busy.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film],
            ps_output="/usr/lib/jellyfin-ffmpeg/ffmpeg -i /data/x.mkv -f hls")
        self.run_tool("run")
        self.assertEqual(self.encodes(), [])

    def test_our_own_encode_does_not_look_like_someone_watching(self):
        """The busy gate must tell our ffmpeg apart from a playback transcode,
        or the tool would see itself and never run twice."""
        film = self.add_film("Self.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film],
            ps_output="/usr/lib/jellyfin-ffmpeg/ffmpeg -metadata "
                      "comment=frey-transcode 2026-12-08 -f matroska /x")
        self.run_tool("run")
        self.assertEqual(len(self.encodes()), 1)

    def test_jellyfins_own_argv_is_not_a_transcode(self):
        """The regression that nearly shipped a gate which could never pass.

        The Jellyfin server itself runs as

            /usr/bin/jellyfin --ffmpeg=/usr/lib/jellyfin-ffmpeg/ffmpeg

        so a substring test for "ffmpeg" is true on an idle host, forever.
        Caught 2026-12-08 on the first live `status`, with an empty transcode
        directory. This is that exact line.
        """
        film = self.add_film("Idle.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film],
            ps_output="PID\n/usr/bin/jellyfin "
                      "--ffmpeg=/usr/lib/jellyfin-ffmpeg/ffmpeg")
        self.run_tool("run")
        self.assertEqual(len(self.encodes()), 1,
                         "the server's own argv was read as a transcode")

    def test_ffprobe_is_not_a_transcode(self):
        """ffprobe lives in a directory called jellyfin-ffmpeg, so its path
        contains the string too."""
        film = self.add_film("Probing.mkv", bitrate=20_000_000)
        self.write_scenario(
            [film],
            ps_output="/usr/lib/jellyfin-ffmpeg/ffprobe -v error /data/x.mkv")
        self.run_tool("run")
        self.assertEqual(len(self.encodes()), 1)

    def test_jellyfin_down_defers_the_encode(self):
        film = self.add_film("NoJF.mkv", bitrate=20_000_000)
        self.write_scenario([film], jellyfin_running=False)
        self.run_tool("run")
        self.assertEqual(self.encodes(), [])

    # -- the happy path --------------------------------------------------

    def test_a_verified_encode_replaces_the_original_under_its_own_name(self):
        film = self.add_film("Good.mkv", size_mb=50, bitrate=20_000_000)
        self.write_scenario([film])
        out = self.run_tool("run").stdout
        self.assertIn("done in", out)
        # Same path as before: the filename deliberately does not change.
        self.assertTrue(film[0].exists())
        self.assertEqual(film[0].stat().st_size, 4 * 1024 * 1024)
        self.assertFalse((film[0].parent / (film[0].name + ".frey-old")).exists())
        self.assertFalse((film[0].parent / (film[0].name + ".frey.part")).exists())
        sidecar = json.loads((film[0].parent / ".frey-transcode.json").read_text())
        self.assertEqual(sidecar["output"]["codec"], "h264")
        self.assertGreater(sidecar["saved_bytes"], 0)
        radarr = [c["radarr"] for c in self.calls() if "radarr" in c]
        self.assertTrue(any(r.startswith("PUT") for r in radarr),
                        "never unmonitored in radarr")
        self.assertTrue(any("command" in r for r in radarr),
                        "never asked radarr to rescan")

    def test_the_encode_is_niced_inside_the_container(self):
        """`nice` on the docker exec client would not reach the container's
        task, so it has to appear in the exec'd command itself."""
        film = self.add_film("Nice.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        self.run_tool("run")
        self.assertTrue(self.encodes()[0]["nice"])
        self.assertIn("-threads 2", self.encodes()[0]["args"])
        self.assertIn("libx264", self.encodes()[0]["args"])

    def test_dry_run_changes_nothing(self):
        film = self.add_film("Dry.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        before = film[0].stat().st_size
        out = self.run_tool("run", "--dry-run").stdout
        self.assertIn("would encode", out)
        self.assertEqual(self.encodes(), [])
        self.assertEqual(film[0].stat().st_size, before)
        self.assertFalse(
            (film[0].parent / ".frey-transcode.json").exists())

    def test_max_per_run_is_honoured(self):
        a = self.add_film("A.mkv", bitrate=20_000_000)
        b = self.add_film("B.mkv", bitrate=20_000_000)
        self.write_scenario([a, b])
        out = self.run_tool("run").stdout
        self.assertEqual(len(self.encodes()), 1)
        self.assertIn("max_per_run", out)

    # -- --only ----------------------------------------------------------
    #
    # These two are a pair on purpose. The scan returns the library in
    # os.walk order, so without the filter exactly one of the two films is
    # converted and WHICH one is whatever readdir happened to give. Asserting
    # both directions means an ignored --only has to fail one of them.

    def test_only_converts_the_named_film_and_not_the_first_one_scanned(self):
        a = self.add_film("Early.mkv", bitrate=20_000_000)
        b = self.add_film("Wanted 1978.mkv", bitrate=20_000_000, vcodec="vc1")
        self.write_scenario([a, b])
        self.run_tool("run", "--only", "1978")
        encoded = [c["ffmpeg"] for c in self.encodes()]
        self.assertEqual(len(encoded), 1)
        self.assertIn("Wanted 1978.mkv", encoded[0])
        self.assertEqual(a[0].stat().st_size, 50 * 1024 * 1024,
                         "converted a film nobody asked for")

    def test_only_converts_the_other_film_when_that_is_the_one_named(self):
        a = self.add_film("Early.mkv", bitrate=20_000_000)
        b = self.add_film("Wanted 1978.mkv", bitrate=20_000_000, vcodec="vc1")
        self.write_scenario([a, b])
        self.run_tool("run", "--only", "Early")
        encoded = [c["ffmpeg"] for c in self.encodes()]
        self.assertEqual(len(encoded), 1)
        self.assertIn("Early.mkv", encoded[0])
        self.assertEqual(b[0].stat().st_size, 50 * 1024 * 1024,
                         "converted a film nobody asked for")

    def test_only_matching_nothing_converts_nothing(self):
        """A typo must not fall back to converting whatever was first. The
        encode is hours long and deletes a 22 GB original at the end of it."""
        film = self.add_film("Present.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        result = self.run_tool("run", "--only", "not-in-the-library")
        self.assertEqual(self.encodes(), [])
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing matches", result.stdout)

    def test_only_does_not_shrink_the_candidate_gauge(self):
        """`frey_transcode_candidates` counts the backlog, not this run's
        slice of it. Filtering the metric would report the library as clean
        while files that cannot be streamed were still sitting there."""
        a = self.add_film("One.mkv", bitrate=20_000_000)
        b = self.add_film("Two.mkv", bitrate=20_000_000)
        self.write_scenario([a, b])
        self.run_tool("status", "--only", "One")
        text = (self.metrics / "media_transcode.prom").read_text()
        self.assertIn("frey_transcode_candidates 2", text)

    # -- the bitrate ceiling ---------------------------------------------

    def test_the_encode_is_capped_at_the_link_budget(self):
        """CRF promises nothing about bitrate. LOTR 1978 left a CRF 20 encode
        at 15.1 Mbps -- still over the 15 Mbps that selected it -- so four
        hours bought a codec fix and no bandwidth fix. VBV is what makes the
        output bitrate a guarantee rather than a hope."""
        film = self.add_film("Grainy.mkv", bitrate=22_000_000, vcodec="vc1")
        self.write_scenario([film])
        self.run_tool("run")
        args = self.encodes()[0]["args"]
        self.assertIn("-maxrate 6000000", args)
        self.assertIn("-bufsize 12000000", args)

    def test_our_own_output_still_over_budget_is_reported(self):
        """`already_ours` stops an encode loop, and used to make this
        invisible forever: the file was skipped silently while still being
        unplayable for the very reason it was selected."""
        film = self.add_film("Ours.mkv", bitrate=15_100_000,
                             comment="frey-transcode 2026-12-21 crf20 maxrate0")
        self.write_scenario([film])
        out = self.run_tool("status").stdout
        self.assertIn("STILL over", out)
        self.assertIn("15.1 Mbps", out)
        text = (self.metrics / "media_transcode.prom").read_text()
        self.assertIn("frey_transcode_over_budget 1", text)
        # ...and it is still not converted without being asked.
        self.run_tool("run")
        self.assertEqual(self.encodes(), [])

    def test_force_reconverts_one_of_our_own(self):
        film = self.add_film("Ours.mkv", bitrate=15_100_000,
                             comment="frey-transcode 2026-12-21 crf20 maxrate0")
        self.write_scenario([film])
        self.run_tool("run", "--force", "--only", "Ours")
        self.assertEqual(len(self.encodes()), 1)

    def test_a_converted_file_within_budget_is_not_reported(self):
        """Only the ones that missed the target, or the report is noise."""
        film = self.add_film("Fine.mkv", bitrate=4_400_000,
                             comment="frey-transcode 2026-12-21 crf20 maxrate6000000")
        self.write_scenario([film])
        out = self.run_tool("status").stdout
        self.assertNotIn("STILL over", out)
        text = (self.metrics / "media_transcode.prom").read_text()
        self.assertIn("frey_transcode_over_budget 0", text)

    # -- the read-only library -------------------------------------------

    def test_the_encode_is_written_to_the_staging_dir_not_beside_the_film(self):
        """jellyfin mounts the library READ-ONLY, so an encode aimed beside the
        original dies with "Read-only file system" the moment it opens its
        output -- which is what the first live run did. It must be written to
        the read-write staging mount and renamed in once it verifies."""
        film = self.add_film("Staged.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        self.run_tool("run")
        encoded = [c["ffmpeg"] for c in self.encodes()]
        self.assertEqual(len(encoded), 1)
        self.assertTrue(encoded[0].startswith("/transcodes/"),
                        "ffmpeg aimed at %s, which is read-only" % encoded[0])
        # ...and nothing is left behind in it afterwards.
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_a_missing_staging_dir_defers_the_encode(self):
        """Without it there is nowhere writable to put the output at all."""
        film = self.add_film("NoStaging.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        self.staging.rmdir()
        out = self.run_tool("run").stdout
        self.assertEqual(self.encodes(), [])
        self.assertIn("staging directory", out)

    # -- the Radarr key --------------------------------------------------

    def test_the_key_is_read_from_the_environment_file_when_run_by_hand(self):
        """The systemd unit loads the EnvironmentFile; a human does not, and
        every Radarr call then returned None -- reported as "not tracked",
        indistinguishable from a movie Radarr does not know."""
        film = self.add_film("ByHand.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        (self.root / "transcode.env").write_text(
            "# managed by ansible\nFREY_RADARR_API_KEY=testkey\n")
        del self.env["FREY_RADARR_API_KEY"]
        out = self.run_tool("run").stdout
        self.assertNotIn("not tracked", out)
        self.assertEqual(len(self.encodes()), 1)
        puts = [c for c in self.calls()
                if "radarr" in c and c["radarr"].startswith("PUT")]
        self.assertTrue(puts, "never unmonitored, so the key never arrived")

    def test_no_key_anywhere_refuses_rather_than_encoding_unguarded(self):
        """With no key the unmonitor cannot be done OR checked, so proceeding
        would leave a monitored movie below cutoff -- one RSS run from
        re-downloading the original over a metered uplink."""
        film = self.add_film("NoKey.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        del self.env["FREY_RADARR_API_KEY"]
        result = self.run_tool("run")
        self.assertEqual(self.encodes(), [])
        self.assertIn("REFUSED", result.stdout)
        self.assertTrue(film[0].exists())

    def test_metrics_are_written(self):
        film = self.add_film("Metric.mkv", bitrate=20_000_000)
        self.write_scenario([film])
        self.run_tool("run")
        text = (self.metrics / "media_transcode.prom").read_text()
        self.assertIn("frey_transcode_candidates", text)
        self.assertIn("frey_transcode_saved_bytes_total", text)
        self.assertIn("frey_transcode_failures 0", text)


if __name__ == "__main__":
    unittest.main()
