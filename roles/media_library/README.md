# media_library

Playback and browsing: Jellyfin, Navidrome, Audiobookshelf, Seerr, AudioBookRequest,
Maintainerr and Jellystat.

This is the half of the media stack that works with **no internet at all**.
Parked off-grid it is the only half that matters, which is why it is a
separate module from [`media_acquisition`](../media_acquisition/README.md) and
why it creates the directories and network it needs rather than assuming the
other module ran first.

## Service Hostnames

| Service | URL (and aliases) | Purpose |
| --- | --- | --- |
| Jellyfin | `jellyfin.frey` | Film, TV, music |
| Navidrome | `navidrome.frey` | Music and Subsonic-compatible clients |
| Audiobookshelf | `audiobookshelf.frey`, `books.frey` | Audiobooks and podcasts |
| Seerr | `seerr.frey`, `requests.frey`, `jellyseerr.frey` | Request films and shows |
| AudioBookRequest | `audiobookrequest.frey`, `bookrequests.frey` | Request audiobooks |
| ReadMeABook | `readmeabook.hub.frey` | Audiobook requests and downloads |

ReadMeABook is deployed alongside AudioBookRequest. Its first-run setup uses
Frey SSO, the existing Audiobookshelf library and Prowlarr, and a separate
`readmeabook` qBittorrent category. Access is initially limited to
`frey_admins` while the new workflow is being verified. The app's config,
PostgreSQL and Redis directories under `appdata/readmeabook` must be backed up
together; `config/.secrets` is needed to decrypt its saved credentials.
ReadMeABook connects to Audiobookshelf with a read-only account: its automatic
matching cannot rewrite existing book metadata. Audiobookshelf's filesystem
watcher picks up imported files. For German catalogue results without a matching
Audible ID, Frey also checks the indexed title and author, preserving edition
names and refusing an unqualified single-word title match. This is an inference when the
library item has no language or narrator metadata; ambiguous matches are left
unmatched and can be matched in Audiobookshelf by hand.

AudioBookBay searches go through the VPN-isolated Jackett instance and
Prowlarr. Jackett's AudioBookBay adapter uses public searches and does not
accept AudioBookBay usernames or passwords; its own generated API key is used
to connect Prowlarr. The wiring helper adds the indexer to ReadMeABook while
preserving existing indexer settings. Keep Jackett's appdata backed up so its
API key survives a restore.

ReadMeABook 1.2.13 filters author pages to the Audible region's language even
when the language filter is off. Frey builds a pinned compatibility image that
includes English and German on author pages and accepts the same author's
normalized name across catalogue IDs. It orders the author's likely original
language first, with English as the fallback. Confirmed overrides are in
`media_readmeabook_author_languages`; otherwise the app consults Wikidata's
native or unambiguous spoken/written language and caches the result. These
fields do not always establish a writer's literary language, so check and add
an override if a preference is wrong. The patches verify upstream bundle
checksums and fail the image build if they change; review them before updating
the pin.
**A release is now refused unless its volume number is the one that was
requested.** Upstream builds the set of volume numbers named in a release title
and the volume the request asks for, then rejects a release naming *several*
volumes and one naming *none* when the request has no volume either -- but a
release naming exactly one volume was accepted without that number ever being
compared to the request. Measured on the Pi 2026-12-12: "The Order of
Architects Book 10" satisfied the requests for Books 2, 5 and 11, so each of
those folders held Book 10's audio as a separate 641 MB copy rather than a
hardlink, and all three were marked available -- which is worse than a missing
book, because an available one is never fetched again and plays the wrong
title. Two editions of "The Hunter's Code" took Books 5 and 7 the same way, and
"All Jobs and Classes Book III" took Book I.

The guard is deliberately narrow: it refuses only a positive conflict, where
the release names one volume and the request names a different one. The
requested volume being unknown is a legitimate match for a standalone book --
it also happens when the release's words are fully accounted for by the
requested title -- so that case is left to upstream rather than guessed at.
Box sets still fail upstream's existing check, which is why a pack lands in one
book's folder rather than being split; if that matters, import it by hand.

For indexer searches, accent-free and English article-free titles are tried
after the original when it finds no usable result. Audiobook category restrictions and
matching thresholds remain in place to avoid treating ebooks as audiobooks.
Catalogue language does not prove the language of a torrent: inspect ambiguous
releases when the spoken language matters.

### What upgrading past 1.2.13 costs

Upstream is at 1.4.0 and two of its fixes are wanted here — a 180 s Prowlarr
search timeout instead of 60 s, and a nightly retry sweep that starts at most
two searches a minute instead of up to fifty at once. Both are upstream issue
#601, and both are real faults this van has hit.

The pin is still 1.2.13 because the patches above are checksum-pinned to the
minified chunks they edit. Surveyed against the real 1.4.0 arm64 image on the
Pi, 2026-12-22:

| | 1.2.13 | 1.4.0 |
| --- | --- | --- |
| patch anchors found | 5 of 5 | **0 of 5** — re-minified from scratch |
| chunk filenames | — | **unchanged**, so each patch's home is known |
| copies of the edition-grouping code | 1 | **37** of 2,271, in **8** identifier spellings |

Three of the five re-derive cheaply, because only identifiers moved
(`b`→`m`, `er`→`es`, `Y`→`et`, `s`→`i`, `i`→`n`). Worth knowing before anyone
reads the 1.4.0 release notes and assumes the volume work is done upstream:
**the volume bug is still there.** 1.4.0 still reads

```js
if(a.size>1||0===a.size&&null===m)return!1;
```

which still never compares the release's volume to the requested one. 1.4.0's
"volumes of one series are no longer merged into one book" fixes works
*merging* — a different code path — so the guard above is still load-bearing,
and shipping 1.4.0 without it reintroduces the wrong-book bug in full.

`patchWorks` is the one that costs, and the question of whether it is still
needed is **answered: yes.** Edition grouping left `works_service` for shared
module `33614`, and 1.4.0 no longer builds a grouping *key* at all — it decides
pairwise, in a predicate that returns "these two are different books". Read in
full, that predicate compares the series (by ASIN or normalised name), the
parsed `seriesPart`, a `<prefix> Book N` form in the title or subtitle, and a
trailing number — and **never the language**. So 1.4.0 does not keep German and
English editions apart on its own, and deleting the patch would merge them.

The obstacle is no longer *what* to patch but *where*. The patch itself gets
simpler — one clause added to that predicate, rather than appending a language
component to a key — but turbopack inlines the module into **37** of the 2,271
chunks, and each copy is minified with its own identifiers. The same clause
occurs in eight spellings:

```
if(void 0!==r&&void 0!==i&&r!==i)return!0}if("heal"===r)return!1;
if(void 0!==t&&void 0!==n&&t!==n)return!0}if("heal"===t)return!1;
if(void 0!==t&&void 0!==s&&t!==s)return!0}if("heal"===t)return!1;
   ... and five more (t,i / i,r / r,n / n,t / t,r)
```

One exact string cannot match 37 copies, and exact strings plus a pinned digest
that fails closed is this patch file's entire safety property — the reason an
unreviewed upstream change cannot slip through. Covering them means 37 anchors
and 37 digests, or a regex that gives the property up. Decide that trade
deliberately; it is the whole cost of the upgrade.
| Maintainerr | `maintainerr.frey` | Rule-based library cleanup |
| Jellystat | `jellystat.frey` | Playback statistics |

Each service answers on its own name plus any aliases. The service-name
hostname is always present: renaming one silently breaks every bookmark
pointing at the old name, so friendlier names are added alongside, never
instead.

Offline behaviour: Jellyfin and Audiobookshelf serve from local disk and need
nothing upstream. Seerr needs TMDB to browse, so with no uplink it degrades to
showing what is already requested — the queue still drains later when the
*arrs get a connection.

## Music setup

Open `https://navidrome.hub.frey` and sign in with your Frey account. Authelia
handles web authentication; the first authenticated user becomes Navidrome
administrator. Access is initially limited to `frey_admins` to make this safe.
After an administrator signs in, add `media` to Navidrome's groups in
`inventory/group_vars/all/identity.yml` and deploy the `identity,dashy` tags
if other media users should have access. No separate login is needed for the
web player; Subsonic clients are a different matter and are covered below. It
scans the shared
`/data/media/music` library through a read-only `/music` mount and keeps its
database and cache in `/opt/frey/appdata/navidrome`. Lidarr imports into that
same library using the existing Prowlarr and qBittorrent configuration.
Navidrome continues to play local music while acquisition is stopped or offline.

Traefik and Navidrome use fixed, distinct addresses on their private proxy
network. This keeps Docker startup order from assigning Traefik's trusted
address to Navidrome after a reboot.

### Smart playlists

A smart playlist is rules rather than a list of tracks: Navidrome re-evaluates
it every time it is opened, so it keeps picking up whatever Lidarr has imported
since. Each entry in `media_library.navidrome.smart_playlists`
(`roles/media_library/defaults/main.yml`) is written as a `<name>.nsp` file in
the root of the music library and imported by the scanner.

Frey ships one, `random` - the library in random order, capped at 500 tracks.
`playCount > -1` is upstream's idiom for "every track", because no track can
have been played a negative number of times. Note that `0` would *not* do the
same thing: it would mean "only what somebody has already played", which on a
fresh library is an empty playlist.

Declaring them here rather than dropping files on the Pi is the usual reason: a
file nothing records is a file a rebuild loses. Two things are worth knowing
before adding more:

- **A hand-written .nsp fails one field at a time, in silence.** This happened
  here: `random.nsp` was written on the Pi with the documentation's
  commented-out `limit: 500` line uncommented as-is — unquoted, no comma.
  Navidrome imported the file, dropped that one line, kept the rest, and the
  playlist worked perfectly at 431 tracks with no cap and nothing logged. The
  stored rules in `navidrome.db` were the only place the truth was visible.
  Writing the rules as YAML here is what makes that unexpressible: Ansible
  emits the JSON, and a test asserts every limit is still a number.
- **Removing an entry does not delete the file from the Pi.** That is
  deliberate: this directory is the music library, and a module that sweeps
  unrecognised files out of the media tree is a worse idea than an orphaned
  playlist. Delete the `.nsp` by hand.

Random ordering over a whole library is the expensive case upstream warns
about, and this is a Pi 5 running off a van battery. If opening the playlist
gets slow, add `limit: 1000` to its rules rather than assuming the hardware is
the problem.

### Subsonic clients - Cliamp, Symfonium, substreamer

A Subsonic client sends a username and a password on every request and cannot
complete a browser login, so single sign-on cannot cover it. Navidrome's own
answer is to let the proxy exempt the Subsonic API and have Navidrome
authenticate that one route itself, and that is what Frey does: `/rest/` is
exempt from Authelia and every other path on `navidrome.hub.frey` stays behind
it. The web player is unchanged.

The exemption is one line - `subsonic_bypass: true` on the `navidrome` entry in
`inventory/group_vars/all/identity.yml` - and the four conditions that keep it
safe are written out directly above it. Read them before copying it anywhere
else. The generic `api_bypass` does not cover this: `/rest/` is not `/api`,
`/feed` or `/ping`.

Once per person:

1. Sign in to `https://navidrome.hub.frey` with your Frey account. That is the
   SSO login, and signing in is also what creates the Navidrome account.
2. Open the account menu, change the password, and set one. **Not your Frey SSO
   password.** `/rest/` accepts this one without Authelia, and older Subsonic
   clients put it in the query string, so it is deliberately a weaker
   credential than the one that opens everything else in the van.
3. In the client - `cliamp setup`, then Navidrome / Subsonic - give the server
   as `https://navidrome.hub.frey`, with that username and that password.
4. `https://`, not `http://`. Plain HTTP does redirect and the client will
   follow it, but the first request carries the password in cleartext before it
   does. The device also needs the Frey root certificate, the same one
   `docs/IDENTITY.md` has you install for every other service; a client that
   cannot be given a CA has no safe way in here.

Step 2 is only possible because the exemption also turns Navidrome's user
editing back on. The two are a pair and the compose template derives one from
the other: with SSO covering every path there is nothing a Navidrome password
could be used for, so editing stays off and nobody sets one believing it means
something. Switching `subsonic_bypass` off therefore stops Subsonic clients
working *and* takes the password field away again, which is the honest
behaviour but will look like two faults.

`scripts/identity-check.sh` asserts both halves of this from a laptop: that
`/rest/` reaches Navidrome rather than the login page, and that Navidrome still
refuses a password it does not know.

## The Pi 5 Cannot Transcode

The Pi 5's hardware video encoder was **physically removed**; only an HEVC
decoder remains. Every Jellyfin transcode is therefore pure software, and it
competes with FreyHub and SSH for the same four cores. FreyHub is the only way
into this machine — no Ethernet, no console — so Jellyfin is capped at 2 CPUs
and 2 GB.

The real fix is never to transcode. The quality profiles in
`media_acquisition` target 1080p H.264 with AAC audio for exactly this reason:
phones, tablets and laptop browsers all direct-play that, and browsers in
particular will transcode HEVC or non-stereo audio.

If playback stutters, check whether Jellyfin is transcoding before blaming
the network:

```bash
curl -sS -H "Host: jellyfin.frey" http://10.20.0.1/Sessions \
  -H 'Authorization: MediaBrowser Token="<token>"' | jq '.[].TranscodingInfo'
```

`devices: []` in `defaults/main.yml` is deliberate — Jellyfin's V4L2 support
for the Pi's HEVC decoder is partial, and a half-working hwaccel is worse than
none. The hook is there if you want to experiment.

## Converting The Files That Cannot Be Streamed

Since the Pi cannot transcode in realtime, a file that *needs* transcoding is
a file that cannot be watched. `frey-transcode` converts those once, offline,
so every later play is a direct play.

Measured 2026-12-08, three files out of 187 were in that position:

| File | Bitrate | Video | Why it fails |
| --- | --- | --- | --- |
| LOTR (1978) | 22.3 Mbps | **VC-1** | no hardware decode *and* no client direct-plays it, so both a software decode and a software encode: **0.886x realtime on an idle Pi** |
| The Wild Robot | **37.7 Mbps** | h264 | above what the AP can carry |
| War of the Rohirrim | **29.7 Mbps** | h264 | at the edge of it |

The AP is 2.4 GHz at 20 MHz wide and a client links at 72.2 Mbit/s PHY — call
it 35–40 Mbit/s of real TCP, shared with the uplink radio. So ~15 Mbps is the
honest ceiling for comfortable playback, and 37.7 Mbps simply cannot work.
Re-encoding all three to ~4.5 Mbps H.264 + AAC takes **76 GB to ~12 GB**. The
storage is a side effect: the NVMe is 23% used with 2.7 TB free.

```bash
frey-transcode status           # candidates, and what they would become
frey-transcode run --dry-run    # decide everything, change nothing
frey-transcode run              # convert up to max_per_run (default 1)
frey-transcode run --only 1978  # convert one named title first
frey-transcode run --force --only 1978   # re-convert one of our own outputs
```

**CRF alone does not fix the bandwidth half of the problem, and that cost a
four-hour encode to learn.** A file is a candidate either for its codec or for
having a bitrate above what the AP carries — and a pure CRF encode makes no
promise at all about bitrate. LOTR 1978 came out of CRF 20 at **15.1 Mbps**
against an estimate of 4.5, because 1978 hand-drawn animation is full of film
grain and grain is the most expensive thing there is at a fixed quality
target. The codec was fixed; the bandwidth problem sat exactly where it
started, one notch under the threshold that had selected the file.

So `max_output_mbps` (6) is applied as VBV, `-maxrate` with a two-second
`-bufsize`. CRF still drives quality and still produces a small file for
content that deserves one; the cap only binds where CRF would have overshot
the link. And because a converted file is never re-converted automatically —
that is what prevents an encode loop — one that *misses* the target must not
become invisible: `status` lists them under "already converted, and STILL
over", `frey_transcode_over_budget` counts them, and `--force` is how a human
re-encodes one.

**Name the title you are waiting for.** The scan returns the library in
`os.walk` order and `max_per_run` is 1, so a bare `run` converts whichever
file the walk reached first — which on 2026-12-21 was *The Wild Robot*, while
the film somebody was actually trying to watch sat third and would not have
been reached for three runs and roughly eight hours of encoding. `--only`
matches a case-insensitive substring of the path below `media/` and changes
nothing else: every gate, the Radarr bookkeeping, the verify and the swap all
still apply, and a `--only` that matches nothing **refuses** rather than
falling back to whatever was first. It deliberately does not narrow
`frey_transcode_candidates`, which has to keep counting the whole backlog.

**Expect ~0.55–0.67x realtime, so budget hours and walk away.** Measured
2026-12-21 on the same film, twice: 0.55x converting the 22.3 GB VC-1 source
(245 min), and 0.66x re-encoding the result under the VBV cap (203 min). The
software VC-1 decode and the cap's rate control each cost about the same
amount, which is why neither pass beat the 0.829x the defaults record for a
plain H.264 source. **Do not read an early sample as the rate** — the first
two minutes of the capped pass measured 0.33x and implied a 6.8 hour job
against a 6 hour unit timeout; over the whole film it was 0.66x and finished
comfortably. The encoder sat at **199% of one core against the container's
`cpu.max` of 2.0**, so the cgroup bounds it, not `threads` — there is no speed
to be found in that setting, and a 133-minute film is therefore a three-hour
job. Measure with the encoder's own read position
(`/proc/<pid>/fdinfo/<fd>` for the source file) rather than the size of the
output, which tracks scene complexity and not progress.

**It runs on the Pi, which is the slow option, because the network is
slower.** Pulling 28 GB to a laptop over 35 Mbit/s costs ~1.8 h before any
encoding starts and the result has to come back; the Pi reads and writes the
same NVMe at GB/s. Even at 0.8x realtime it wins end to end, and it needs
nobody present.

**Jellyfin picks the new file up by itself; no library scan is needed.** The
Movies library has `EnableRealtimeMonitor`, and the swap is two renames in a
watched directory, so Jellyfin's `LibraryMonitor` sees it. Measured 55 seconds
after the swap on 2026-12-21:

```
LibraryMonitor: "The Lord of the Rings" (".../The Lord of the Rings 1978 ...") will be refreshed
MovieMetadataService: File changed, pruning extracted data: ".../The Lord of the Rings 1978 ..."
```

That second line is the one that matters: Jellyfin caches `MediaStreams` and
decides whether to transcode from the *cached* codec, so without a re-probe it
would have gone on believing the file was VC-1 and planning a transcode for a
file that no longer needs one.

**It runs ffmpeg inside the jellyfin container**, which is the important
safety property: that container is capped at 2.0 of the 4 cores, so a
three-hour encode structurally *cannot* starve the gateway. Note that `nice`
on a `docker exec` does **not** reach the exec'd process — it nices the
client — so the nice level is applied inside the container, where
`/usr/bin/nice` and `/usr/bin/ionice` both exist.

`veryfast` is the preset, and that was measured rather than assumed. On this
Pi with a 1080p H.264 source at CRF 20: **veryfast 0.829x → 4.4 Mbps, medium
0.385x → 5.2 Mbps.** `medium` is 2.2× slower *and* produced the bigger file on
this content, so it buys nothing here.

### What stops it eating a 22 GB original

It deletes the source once it believes the replacement is good, so the
refusals are the design:

- **Radarr is unmonitored *before* the encode starts.** These are tracked as
  `Remux-1080p`, at or above the `HD-1080p` profile's cutoff; replacing the
  file leaves it below that, and a monitored movie below cutoff is one RSS run
  away from re-downloading the 28 GB original over a metered uplink. If the
  unmonitor cannot be confirmed, the encode never begins — a two-hour job is
  not started unless it can be finished safely.

  **That guard was inert when the tool was run by hand**, which is how the
  tool is meant to be used. Radarr's key lives in `transcode.env`, the
  systemd unit loads it as an `EnvironmentFile`, and a human shell does not —
  so every Radarr call returned nothing and the run reported `radarr: not
  tracked, or unreachable`, which is also exactly what a movie Radarr does not
  know looks like. The tool now reads that file itself when the environment
  has no key, and **refuses outright** when there is no key in either place:
  with no key the unmonitor can neither be done nor checked, and proceeding is
  the dangerous direction. Found 2026-12-21, against a title that happened to
  be unmonitored already.
- **The output must verify**: ffprobe as H.264, carry audio, and match the
  source duration within `duration_tolerance_s`. A truncated encode is the
  failure that matters and that is where it shows up.
- **The encode is written to jellyfin's `/transcodes` mount, not beside the
  film.** The library is mounted **read-only** in that container — correctly,
  since a media server has no business writing it — so an output aimed beside
  the original dies the moment ffmpeg opens it:
  `Error opening output ... Read-only file system`. That is exactly how the
  first live run ended, on 2026-12-21. `/transcodes` is read-write and on the
  *same filesystem* as the library, so the verified result is renamed into
  place and the swap below is still two renames on one filesystem. Jellyfin's
  own playback transcodes go to `/config/cache`, so nothing else writes there.
- **The swap is two renames on one filesystem**, so there is no window with a
  half-written file. A crash between them leaves a visible `.frey-old` beside
  the film, and the next run **refuses to touch that title** until somebody
  has looked.
- **It never re-converts its own output.** Every file it writes carries
  `comment=frey-transcode <date>`, which is also how the "is someone
  watching?" gate tells our ffmpeg apart from a playback transcode — without
  that, the tool would see itself and never run.
- Gates: jellyfin running, no other ffmpeg inside it, load, SoC temperature,
  free space, and one file per invocation. A skipped run is the normal outcome.

**The filename deliberately does not change.** Rewriting `REMUX VC-1` into
something truthful would risk breaking the library's match for an operation
that has already deleted the original, and Jellyfin and ffprobe both report
the real codec from the container anyway. The truth goes in a
`.frey-transcode.json` sidecar beside the file, and into
`media_transcode.prom` as `frey_transcode_candidates`,
`frey_transcode_saved_bytes_total` and `frey_transcode_failures`.

**The timer ships disabled** (`transcode.timer_enabled: false`). This is a
one-off cleanup, and the acquisition policy now hard-rejects VC-1, so new
candidates should be rare enough that running it by hand is the honest answer.
Only `movies` is scanned: the *arr bookkeeping is implemented for Radarr, and
episodes measured 8–14 Mbps, under the threshold.

## Jellyfin 12

This deploys Jellyfin **12.3**, a major jump from the 10.x the archived stack
ran. What changed:

- Legacy authorization is disabled by default.
- The `/emby/*` and `/mediabrowser/*` routes are gone; old third-party clients break.
- The database migration is **one-way** — 10.x cannot be restored from it.
- Plugins must be **removed before** migrating an existing 10.x config.

This deployment is greenfield, so none of that bites. **Do not point it at an
old 10.x config directory** without backing up first and uninstalling plugins.
This is also why Jellyseerr is gone: its Jellyfin authentication does not
survive the rework, and it is discontinued upstream. Seerr is the maintained
continuation of Overseerr and Jellyseerr both.

## Jellyfin Setup Is A Browser Step

`configure.provision_jellyfin` defaults to **false**. The API path exists in
`tasks/configure.yml` but it does not work on Jellyfin 12.3: the
`/Startup/Configuration` and `/Startup/Complete` calls are accepted while
`/Startup/User` does not create the administrator. Since every step tolerated
failure, the first deploy completed the wizard anyway and produced a server
with no account able to log in — and completing the wizard is a one-way door.

That has since been made safe (completion is gated on the admin actually
existing) but the automation is still off, because a convenience that can
brick admin access is not a convenience.

So: open `http://jellyfin.frey`, run the two-minute wizard, then add the three
libraries, all pointing into the read-only `/data/media` mount:

| Library | Type | Path |
| --- | --- | --- |
| Movies | Movies | `/data/media/movies` |
| TV Shows | Shows | `/data/media/tv` |
| Music | Music | `/data/media/music` |

The deploy prints this same list at the end of every run.

**Seerr's first run is deliberately not automated.** Its settings live in a
JSON file whose schema changes between versions, and a malformed seed does not
fail politely — it stops the container from starting. Trading a two-minute
form for a chance of a dead request service in a van with no internet is a bad
deal. The run prints the URLs and API keys to paste in.

## Required Variables

Shared values come from `media` in `inventory/group_vars/all/media.yml`.
Everything else is in `defaults/main.yml`. No vault entries are required;
the Jellyfin admin password and Jellystat's secrets are generated on first
deploy into `/opt/frey/appdata/.media-keys.json` (mode 0600).

Read the generated Jellyfin admin password with:

```bash
sudo jq -r .jellyfin_admin_password /opt/frey/appdata/.media-keys.json
```

## Validation

```bash
docker compose -f /opt/frey/stacks/media_library/docker-compose.yml ps

# Jellyfin answering through Traefik
curl -sS -H "Host: jellyfin.frey" http://10.20.0.1/System/Info/Public | jq

# Libraries exist and point at /data/media
curl -sS -H "Host: jellyfin.frey" http://10.20.0.1/Library/VirtualFolders \
  -H 'Authorization: MediaBrowser Token="<token>"' | jq '.[].Locations'

# From a FreyHub client, the real test
# open http://jellyfin.frey in a browser
```

## Notes

- Jellyfin mounts `/data/media` **read-only**. It plays; the *arrs write.
  Nothing here can delete the library.
- Transcode scratch goes to the NVMe, not a RAM tmpfs — a 1080p transcode can
  write gigabytes and would OOM the Pi.
- Jellystat's PostgreSQL is on the internal network only, never on
  `frey_proxy`. Turn the pair off with
  `media_library.services.jellystat.enabled: false` if you want the RAM back.
- There is no HTTPS yet, so everything is plain `http://`. Some mobile apps
  insist on TLS; clients must trust the Frey root CA.
