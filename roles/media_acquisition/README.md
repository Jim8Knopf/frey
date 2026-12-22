# media_acquisition

Indexer search, downloading and import: Prowlarr, Sonarr, Radarr, Lidarr,
Chaptarr, Bazarr, qBittorrent, Byparr, Recyclarr, Cleanuparr and Unpackerr.

This is the half of the media stack that needs internet. It is a separate
module from [`media_library`](../media_library/README.md) so it can be paused,
stopped or disabled without touching playback — which is what you want when
the van is parked somewhere with no uplink.

## What It Does

- Creates the single `/data` tree that makes imports hardlinks rather than copies.
- Deploys the stack with no published host ports; every UI is reached through Traefik.
- Seeds each app's API key *before* first start, then wires the services to
  each other over their REST APIs.
- Keeps TRaSH-guide quality profiles in sync through Recyclarr.
- Pauses downloading when the uplink is unusable, including behind a captive portal.

## Required Variables

Day-to-day knobs live in **`inventory/group_vars/all/media.yml`**:
`media_enable` (which services run) and
`media_vpn` (the tunnel). You should not need to edit this role to run the
stack.

Shared values come from `media` in `inventory/group_vars/all/media.yml`:
`data_dir`, `appdata_dir`, `user.{name,uid,gid}`, `umask`, `languages`,
`network.{name,subnet}`. Structure lives in `defaults/main.yml`.

Nothing has to be put in the vault. API keys and the qBittorrent password are
generated on first deploy and persisted at `/opt/frey/appdata/.media-keys.json`
(mode 0600). Define `vault_media_api_keys` if you would rather pin them so a
rebuild reproduces the same values:

```yaml
vault_media_api_keys:
  sonarr: "32 hex characters"
  radarr: "32 hex characters"
  qbittorrent_password: "something you choose"
  qbittorrent_username: "media_admin"      # optional; defaults to admin
```

### Changing qBittorrent's WebUI login

Both halves live in the vault, and the vault is the only place to change
them. One deploy moves all four consumers together: qBittorrent's own
preferences, the download-client entry in each of the four *arrs, and the
download-gate script.

```bash
ansible-vault edit inventory/group_vars/all/secrets.yml \
  --vault-password-file .vault_pass
ansible-playbook -i inventory/hosts.yml playbooks/site.yml \
  --tags media_config --vault-password-file .vault_pass
```

**Do not change them in qBittorrent's web UI.** That moves one side only. The
*arrs keep sending the old credential, every poll comes back `401`, and they
report *"All download clients are unavailable due to failures"* while
qBittorrent itself looks perfectly healthy — with a `Username` in its config
that appears nowhere in this repository. The deploy is authoritative and will
put the vault's values back.

### Rotating the password, and the deadlock to avoid

Changing `qbittorrent_password` in the vault is **not** a plain re-deploy.
`setPreferences` is the only route to a running container, and reaching it
requires logging in with the credential you are trying to replace — so the
deploy authenticates with the new password against a qBittorrent that still
has the old one, fails, and retries for the full ten-minute API budget.

The order that works, and the reason for each step:

```bash
# 1. Stop it FIRST. A running qBittorrent holds its preferences in memory and
#    writes the whole file back out, silently discarding anything Ansible put
#    there - including the hash this procedure depends on.
sudo docker stop qbittorrent

# 2. Move the config aside. Clearing just the password line is not enough once
#    qBittorrent has migrated the file (see below): the role writes the legacy
#    key, and a migrated config ignores it.
sudo mv /opt/frey/appdata/qbittorrent/qBittorrent/qBittorrent.conf \
        /opt/frey/appdata/qbittorrent/qBittorrent/qBittorrent.conf.old

# 3. Deploy while it is still stopped. The seed template writes a fresh config
#    with both vault credentials, the container comes back up, and the wiring
#    stage then logs in and corrects all four *arrs.
ansible-playbook -i inventory/hosts.yml playbooks/site.yml \
  --tags media_acquisition --vault-password-file .vault_pass
```

Losing the old config costs nothing: every other preference is re-applied
through the API in the same run, and the torrents and their categories live in
`BT_backup/` and `categories.json`, not in `qBittorrent.conf`.

If you skip step 1, the symptom is qBittorrent logging
*"The WebUI administrator password was not set. A temporary password is
provided for this session"* on every start, because its own rewrite dropped
the seeded hash and it fell back to a random one.

qBittorrent reads the legacy `[Preferences]` `WebUI\…` keys this role seeds and
migrates them into a `[WebUI]` section of its own on first write, which is why
the stored keys are bare names rather than the prefixed ones in the template.

A banned IP (*"Your IP address has been banned after too many failed
authentication attempts"*) is held in memory only, so `docker restart
qbittorrent` clears it. Read the current password with:

```bash
sudo python3 -c 'import json; print(json.load(
  open("/opt/frey/appdata/.media-keys.json"))["qbittorrent_password"])'
```

## Service Hostnames

| Service | URL | Purpose |
| --- | --- | --- |
| Prowlarr | `http://prowlarr.frey` | Indexers — add them here only |
| Sonarr | `http://sonarr.frey` | TV |
| Radarr | `http://radarr.frey` | Movies |
| Lidarr | `http://lidarr.frey` | Music |
| Chaptarr | `http://chaptarr.frey` | Audiobooks and ebooks |
| Bazarr | `http://bazarr.frey` | Subtitles |
| qBittorrent | `http://qbittorrent.frey` | Torrent client |
| Cleanuparr | `http://cleanuparr.frey` | Stuck-download cleanup |

Soularr's administrator-only interface is at `https://soularr.hub.frey`.
Its configuration is managed by Ansible and edits made in the UI are replaced
on the next deploy. Recyclarr has no web interface; `https://recyclarr.hub.frey`
opens the media acquisition stack in Dockge for status and logs. Byparr and
Unpackerr have no web UI.

## Cleanuparr

Cleanuparr is configured over its REST API rather than by rendering a file,
because it has neither: its settings live in its own SQLite database, and
upstream dropped environment-variable configuration when v2 moved everything
into the UI. `PORT`, `PUID`, `PGID`, `UMASK`, `TZ` and the database variables
are the only environment knobs left, which is also why its `PUID` must be
pinned explicitly — the image defaults to 1000 and then cannot create a file
in the `media`-owned config directory.

`tasks/configure/cleanuparr.yml` registers qBittorrent as its download client,
registers Sonarr, Radarr and Lidarr with the same API keys Ansible seeded them
with, and switches the queue cleaner on. Defaults live under
`media_acquisition.cleanuparr_wiring`.

**The stalled rule is not part of the queue cleaner configuration**, even
though the database keeps it as a child of that config and the UI draws it
inside the same panel. It has its own controller, `/api/queue-rules/stall`
(`POST` to create, returning a server-assigned id; `PUT /stall/<id>` to
update). Sending it as a `stallRules` list inside the `queue_cleaner` body
instead is the trap: Cleanuparr answers 200, reloads the QueueCleaner job, and
silently drops the rule. Verified 2026-11-19 — after that PUT, `stall_rules`
held zero rows and `GET /api/queue-rules/stall` still returned `[]`. A 200
from `queue_cleaner` is not evidence the rule exists; ask the rule endpoint.

Three things that are easy to get wrong:

- **The API key is the inverse of the *arr keys.** Ansible chooses those and
  seeds them before the container starts; Cleanuparr generates its own when
  the first account is created. So the role reads it back out of Cleanuparr's
  database read-only. Create the account once in the UI — until then the role
  reports Cleanuparr as unwired and changes nothing. Set
  `vault_media_api_keys.cleanuparr` to pin it in the repo instead.
- **A fresh install does nothing.** Every strike counter ships at `0`, which
  disables that category, so the container looks perfectly healthy and cleans
  up nothing.
- **`failed_import_pattern_mode` must be `Exclude` while the pattern list is
  empty.** `Include` means *only* failed imports matching a pattern are
  struck, so an empty list under `Include` is rejected outright and the whole
  queue-cleaner section refuses to save.

Chaptarr is absent on purpose: Cleanuparr has no Chaptarr application type,
and its Readarr type is not a drop-in for it.

### Single sign-on

Cleanuparr is `auth: oidc`, not `forward_auth`. It keeps local accounts no
matter what, so forward auth meant logging in twice — and the only way to stop
that would have been its "disable auth for local addresses" switch, which also
drops the credential requirement on `/api` for everything on FreyHub. Speaking
OIDC itself gives one browser login while `/api` still needs the API key.

**Finish it in the browser once.** Ansible configures the provider but cannot
link it: open Cleanuparr, choose *Sign in with Frey*, and that binds your
account to its OIDC subject (`authorizedSubject`). Only after that is
`media_acquisition.cleanuparr_wiring.oidc.exclusive_mode: true` safe — turning
it on with nothing linked removes local login while no OIDC identity is
accepted yet, which leaves nobody able to sign in. The role never writes
`exclusiveMode` or `authorizedSubject`, so it cannot undo the link.

Three things cost time here and are worth knowing:

- **The container has to trust the Frey CA.** Authelia derives its issuer from
  the request and refuses a plain-HTTP one, so the back channel goes over
  HTTPS through Traefik. Cleanuparr's own `httpCertificateValidation` setting
  does *not* cover the OIDC library's HTTP client — discovery still failed the
  handshake. The role assembles the Pi's public roots plus the Frey root and
  mounts that over the image's bundle, which keeps public TLS verified rather
  than switching verification off.
- **Cleanuparr appends `/api/auth/oidc/callback`** to the redirect URL it is
  configured with. So it is given the bare origin and Authelia registers the
  full path. Get it wrong and Authelia — not Cleanuparr — reports
  `redirect_uri does not match`.
- **It does send PKCE** (S256), confirmed from the URL its own
  `/api/auth/oidc/start` builds, so the Authelia client requires it.

## How The Wiring Works

Ansible reaches the containers **through Traefik with an explicit `Host`
header**, not by hostname:

```bash
curl -H "Host: sonarr.frey" http://10.20.0.1/api/v3/system/status
```

That is the only path that works regardless of how the Pi's own resolver is
configured: dnsmasq answers `*.frey` for FreyHub clients, but the Pi itself is
a separate question, container IPs change, and nothing here publishes a host
port.

Every wiring step reads the current state before writing, so re-running is a
no-op:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/site.yml \
  --tags media_config --vault-password-file .vault_pass
```

Prowlarr is registered *with* each *arr as an "application" at `fullSync`, so
indexers added in Prowlarr propagate everywhere. Add an indexer once.

The public indexer list is declarative: `media_indexers` in
`inventory/group_vars/all/media.yml`. `tasks/configure/indexers.yml` adds any
that Prowlarr is missing, puts the audiobook sources on their own sync
profile, and tags the ones marked `cloudflare: true` so Byparr is actually in
their path. It is a **floor, not a mirror** — nothing is reconfigured or
removed, so private trackers added by hand survive every deploy.

## Spoken Language

English first, German if there is no English, anything else only when there is
neither — and the anything-else copy is replaced automatically once an English
release turns up.

Which languages is `media.languages`; how strict is one flag,
`media_language_require_one`. Both are in `group_vars/all/media.yml`: `false`
(default) keeps the last-resort grab, `true` rejects it and leaves the episode
missing until English or German exists.

`tasks/configure/languages.yml` applies it by creating one custom format per
language ("Language: English", "Language: German") and scoring them on **every**
quality profile:

| release | score | outcome |
| --- | --- | --- |
| English | 500 | grabbed first |
| German | 300 | grabbed when there is no English |
| German **and** English | 800 | best case; both formats match |
| neither | 0 | allowed, ranked last, upgraded away later |

Three things about that are deliberate:

- **No negative scores.** The profile minimum is `0`, so a negative score for
  the unwanted languages is exactly how you build a profile that downloads
  nothing and reports no error. Ranking last is enough.
- **Custom formats, not language profiles.** Sonarr 4 removed language
  profiles outright. Radarr still has a `language` field on the quality
  profile, but it is a hard *filter* — on its default `Original` it rejects an
  English dub of a foreign film — so the task moves it to `Any` and lets the
  scores rank. One mechanism for both apps.
- **Not Recyclarr.** Recyclarr has to fetch the TRaSH Guides over the uplink
  before it does anything, and when that fails it exits rather than carrying
  on. Its nightly run had been failing on DNS continuously, which is why both
  apps had *zero* custom formats and no language preference at all. Anything
  the van needs to be true with the uplink down cannot live there.

`cutoffFormatScore` is set to the English score, so Sonarr stops upgrading
once it has an English release instead of churning forever.

Jellyfin's *audio track* is the other half, and is not settable from here —
see Known Gaps.

## Subtitles, And Why Bazarr Fetched Nothing For Seven Weeks

Bazarr ran from 2026-10-27 to 2026-12-21 and downloaded **not one subtitle**,
while reporting `Up (healthy)` the whole time. Two independent reasons, both
now converged by `tasks/configure/bazarr.yml` (`--tags subtitles`):

**1. No providers were enabled.** `general.enabled_providers` was `[]`. The
seed template said picking them was "a one-time step on first visit to
bazarr.frey" — and claimed they *couldn't* be seeded from Ansible. Half of
that was wrong (they are plain keys in `config.yaml`, not database state) and
the other half is the lesson: **a manual step recorded in a comment is a step
that does not happen.** Seven weeks later nobody had visited.

The three providers in `media_acquisition.subtitles.providers` need no
account, API key or user-agent, verified against Bazarr 1.6.2. Two that look
free and are not — `subf2m` ("User-agent config missing") and `subsource`
("Api_key must be specified") — are deliberately excluded: each **throttles
itself for twelve hours** on a `ConfigurationError`, so enabling a provider
you cannot configure is worse than omitting it. `opensubtitlescom` is much
the best source and wants only a free account; add it once credentials are
vaulted.

**2. A picture is not a subtitle on this host.** This is the subtler one. With
`use_embedded_subs` on and `ignore_pgs_subs` off, Bazarr counted the PGS
tracks already inside a file as satisfying the language profile — so it
reported `missing_subtitles: []` and searched for nothing. Perfectly correct
in general, and exactly wrong here: **PGS and VobSub are images, and Jellyfin
can only deliver them by burning them into the video**, which is a full
re-encode on a Pi with no video encoder. Selecting one turns a direct play
back into the 0.886x-realtime stall that `frey-transcode` exists to remove.
`subtitles.ignore_image_subs` therefore discounts them, which is what sends
Bazarr looking for the text subtitle that streams for free.

The 1978 LOTR went from `missing_subtitles: []` to `['en', 'de']` the moment
that flag flipped, and an English SRT (1,184 cues, 90.56% match, from
subtitlecat) arrived seconds later. Jellyfin's `LibraryMonitor` picked the new
`.en.srt` up by itself 90 seconds after that.

**Still manual:** language *profiles*, and attaching one to a title, really
are database state. The task does not invent them — it **reports** when none
exists, because that is the other state in which Bazarr silently does nothing.

Two tag traps were hit building this, both the same shape as the
`--tags transcode` one in `media_library`: the narrow tag has to be on the
`include_tasks` that *reaches* `configure/`, or no role task runs at all; and
it must **not** go in that include's `apply:`, which would stamp it onto every
wiring task and make the narrow tag run the lot.

## The Resolver, And Why Indexers Kept Breaking

`frey-media-dns` is a dnsmasq container with one job: **delete AAAA records**.

The van's uplink has no usable IPv6 — no address on the uplink interface, no
default IPv6 route, no global IPv6 in any container. Campground resolvers
answer AAAA for Cloudflare-fronted trackers anyway, because the record really
does exist, and Docker's embedded resolver forwards whatever the campground
handed the Pi over DHCP.

.NET's `HttpClient` then connects to an address that cannot be reached:

```
System.Net.Http.HttpRequestException: Resource temporarily unavailable
  (www.limetorrents.fun:443)
```

Prowlarr reports that as "Unable to connect to indexer … typically caused by
DNS/SSL issues", backs the indexer off for hours, and Sonarr and Radarr say
*All search-capable indexers are temporarily unavailable*.

**What makes it so hard to diagnose:** `curl` against the identical URL
succeeds, because curl falls back to IPv4 and .NET does not. Every manual
check says the tracker is fine. Combined with Prowlarr's escalating backoff,
the whole thing looks intermittent and unreproducible.

So the stack resolves through its own dnsmasq with `filter-AAAA`, which also
means a campground's broken or filtering DNS can no longer disable indexers —
the reason this used to come back at every new parking spot.

Prowlarr shares Gluetun's network namespace and uses Gluetun's encrypted DNS
instead, so its queries remain inside the VPN. Gluetun can install IPv6 routes
even when the tunnel has no IPv6 address; in that case AAAA answers can still
send searches to unreachable addresses. `media_vpn.ipv6_enabled: false`
disables IPv6 in that namespace. Only enable it after setting up and testing a
dual-stack VPN. DNS itself remains encrypted through Gluetun.

```bash
# Is it up, and is it actually stripping AAAA?
docker exec sonarr getent ahostsv6 thepiratebay.org
#   ::ffff:162.159.136.6  -> correct: an IPv4-mapped address, no real AAAA
#   2606:4700:7::a29f:8906 -> the resolver is being bypassed
```

Setting `dns:` does **not** replace Docker's embedded resolver — `resolv.conf`
keeps `127.0.0.11` and only its upstream changes — so container-name lookups
(`prowlarr` → `sonarr`) are unaffected. Worth knowing before changing it:
getting that wrong breaks every service-to-service call in the stack.

### When we cannot reach our own upstreams

Preferring public resolvers assumes we can reach them. Libraries, schools,
hotels and corporate guest networks routinely block outbound port 53 to
anything but their own resolver. Then every upstream times out, dnsmasq has
nowhere to forward, and **every lookup in the stack fails at once** — all the
*arrs, not one indexer.

It hides well: NetworkManager gives the *host* the network's resolver, so
`curl` and `ping` on the Pi work while the containers resolve nothing. It
reads as "Prowlarr is broken", then "Lidarr too", then "all of them".

`/usr/local/bin/frey-media-dns-upstream` keeps the upstream list honest. It
prefers `dns.upstreams` and falls back to the uplink's own DHCP resolvers only
while none of ours answers, returning the moment they do. Each candidate is
probed **from inside the resolver container** before being written — the
container's egress is NAT'd and firewalled differently from the host's, so the
host reaching an address is no evidence the container can. `filter-AAAA` keeps
working on the fallback, because it applies to the answer, not the upstream.

The list lives in `servers.conf`, not in `dnsmasq.conf`, because
`servers-file` is the one dnsmasq input re-read on **SIGHUP** — so the
upstreams change without restarting the resolver and dropping the stack's DNS
mid-search. Two traps in that file:

- It is bind-mounted as a single **file**, so the mount follows its inode. It
  must be rewritten in place; an atomic `mv` leaves dnsmasq reading the old
  inode forever and the update appears to work while changing nothing.
- Ansible deploys it with `force: false`. Re-rendering it every deploy would
  overwrite a live fallback with upstreams the current network blocks, taking
  DNS from the whole stack until the timer next ran.

```bash
frey-media-dns-upstream status        # mode now, and what each candidate does
sudo frey-media-dns-upstream apply    # re-select without waiting for the timer
scripts/test-media-dns-upstream.py    # offline tests for the selection logic
```

`frey_media_dns_upstream_mode{mode="preferred|uplink|none"}` reports which set
is live. Set `dns.fallback_to_uplink: false` to refuse the fallback entirely.

## Download Gating

`/usr/local/bin/frey-media-gate` matches downloading to the uplink's real
state. A NetworkManager dispatcher hook fires it on interface events, and a
10-minute timer catches transitions that produce no event — notably a captive
portal you sign into from a phone, which flips the Pi's connectivity verdict
without any interface changing.

```bash
frey-media-gate status     # what it thinks right now
frey-media-gate pause      # force a pause
frey-media-gate resume     # force a resume
```

`nmcli` reporting `portal` counts as **not** usable. That is the point: a
captive portal looks online to an application, and left alone the *arrs will
burn through search attempts against a sign-in page and collect indexer bans.

When the uplink returns, the gate also checks applications reporting indexer
failures. It tests their enabled sources individually, with bounded
concurrency and timeouts, so a slow browser challenge cannot prevent a
working source from clearing its backoff. Sources that still fail are retried
after 30 minutes; a successful test cannot guarantee that a later search will
return a release with peers.

Modes are set by `media_acquisition.uplink_gating.mode`: `pause` (default),
`stop` (also stops the *arr containers after a grace period, to save power
off-grid), or `off`.

## Validation

```bash
# Containers up and healthy
docker compose -f /opt/frey/stacks/media_acquisition/docker-compose.yml ps

# The hardlink contract: these must be the same filesystem
findmnt --target /opt/frey/data/torrents
findmnt --target /opt/frey/data/media

# Prove a hardlink actually happened after an import (link count > 1)
find /opt/frey/data/media -type f -links +1 | head

# Gating
frey-media-gate status
systemctl status frey-media-gate.timer

# Reach a UI the same way Ansible does
curl -sS -H "Host: prowlarr.frey" http://10.20.0.1/api/v1/health \
  -H "X-Api-Key: $(jq -r .prowlarr /opt/frey/appdata/.media-keys.json)"
```

## Deliberate Choices

**VPN configuration.** `media_vpn.enabled` in
`inventory/group_vars/all/media.yml` controls the tunnel. When enabled,
qBittorrent, Prowlarr and Byparr run inside Gluetun's network namespace
(`network_mode: service:gluetun`), so if the tunnel drops its firewall stops
traffic rather than falling back to the venue's network. Traefik serves their
UIs through Gluetun, and Docker network aliases preserve the existing service
names. Local access is limited to the configured media and FreyHub subnets and
the actual proxy network subnet.

With the VPN enabled, qBittorrent's BitTorrent interface is bound to `tun0`.
The shared namespace also has Docker interfaces, and their source-specific
routes can send attempted peer connections toward the killswitch instead of
the tunnel. The WebUI remains available through Gluetun. If peer discovery
stays at zero after the tunnel has recovered, check the interface and DHT
status in qBittorrent; a qBittorrent restart may be needed to rebuild its
session. When the VPN is disabled, the interface restriction is cleared.

The active custom Riseup OpenVPN profile uses TCP to work on restrictive
uplinks. The root-only renewal helper checks the client certificate daily,
renews it before expiry, verifies the key pair and reconnects the dependent
containers after restarting Gluetun. The server certificate is verified against
Riseup's CA and the gateway name by prefix. Renewal uses the working VPN first,
then verified direct HTTPS; if both paths fail, the existing profile remains in
place and the timer retries. The earlier Generous WireGuard credentials remain
in the Ansible Vault.

**The profile names several gateways, not one.** Being advertised by the API is
not being alive: measured 2026-11-17, five of Riseup's sixteen gateways refused
TCP/80 while still listed, and one of them was the gateway the helper had
hardcoded. The tunnel never came up, so every container sharing its network
namespace — qBittorrent, Prowlarr, Jackett, Byparr, slskd — sat in `Created` and
nothing downloaded, with a perfectly healthy uplink. Two things follow from
that, and both matter:

- The helper probes each advertised gateway and writes the reachable ones
  nearest-first, so OpenVPN fails over by itself when one dies. That path needs
  no timer run and nobody in the van, which is the point.
- A gateway going away now triggers reselection on its own. Checking only the
  certificate is what left the profile pointed at a dead gateway indefinitely —
  the certificate was valid the whole time.

`connect-timeout` is 15s rather than OpenVPN's 120s default, so a silent
gateway costs seconds instead of stalling the tunnel for minutes.

**Each gateway is written on three ports, not one.** Riseup serves OpenVPN over
TCP on 80, 1194 and 53 on every gateway, and the profile lists all three per
gateway — grouped by gateway, so an alternate transport is reached after one
failure rather than after every gateway has failed on the same port.

One port was not enough, and the failure mode is nastier than a blocked port.
Measured 2026-11-29 on a tourist-venue uplink: TCP/80 **connected** to every
gateway and then went silent, because the venue transparently proxies port 80 —
it answers the handshake itself and waits for an HTTP request, so OpenVPN's TLS
key negotiation timed out after 60s, forever, on all eight remotes. The uplink
was fine throughout (`generate_204` answered 204). Gluetun stayed unhealthy,
Traefik dropped the routers whose labels live on it, and Prowlarr banned all
seven indexers for 24 hours.

Note what that does to the probe: a transparent proxy **answers**, so the
helper measured every gateway as healthy and ranked them nearest-first while
not one of them could carry a tunnel. **A reachable port is not a usable
transport** — the same shape as "cert validity is not a liveness check". That
is why the fix is alternate ports in the profile rather than a cleverer probe,
and why `frey-riseup-renew` reporting `unchanged` does not mean the tunnel
works.

### Coming back after a long time with no uplink

Two things go stale off-grid, and **neither can repair itself without
internet** — which is what makes the reconnect a distinct problem from the
steady state:

- **The certificate expires.** Riseup issues them for about 35 days. Without
  one the tunnel cannot authenticate at all, however healthy the gateways are.
- **The gateways can all be retired.** Then OpenVPN's own failover is spent and
  it retries forever against a profile that cannot work.

In both cases every download client sharing gluetun's namespace stays down, so
recovery must not wait on a once-a-day timer. Three mechanisms cover it, from
fastest to most stubborn:

| When | What recovers it | Typical delay |
| --- | --- | --- |
| A gateway dies, certificate fine | OpenVPN's own failover across the other remotes | seconds, unaided |
| An uplink appears | `88-frey-riseup-renew` NetworkManager dispatcher hook | seconds |
| Internet returns with no NetworkManager event at all | `frey-riseup-renew.timer`, hourly | ≤1 hour |

That third row is the case worth keeping in mind: an uplink that stayed
associated the whole time while its backhaul was dead may produce no `up`
event. `connectivity-change` usually catches it — that is also how a captive
portal sign-in completing shows up — but the hourly timer is what guarantees it.

The renewal margin is the off-grid tolerance. Renewing at 20 days remaining
rather than 10 means the van is always carrying at least 20 days of validity
when it loses its uplink, and it costs one certificate fetch every ~15 days.

**Having no uplink is not a failure and is not reported as one.** The run
prints `offline` and exits 0, because a failed unit sitting on the monitoring
for as long as the van is parked is a false alarm precisely when it is least
useful. A gateway list that parses but contains nothing usable is the opposite
— that means Riseup changed something — and does fail loudly.

### A flapping uplink must not become a rebuild storm

Every rebuild costs each download client a restart, and while Gluetun is
unhealthy **Traefik deletes the routers whose labels live on it**, so
qBittorrent and Prowlarr answer 404 rather than 502 for the duration. So the
expensive mistake is not failing to rebuild — it is rebuilding when nothing
was wrong.

Measured 2026-11-18, the uplink lost its DHCP lease **47 times in a day** on a
weak venue network while all eight gateways stayed healthy the whole time.
Three things keep that from turning into churn:

- **"No gateway answered" is not "the gateways are gone."** Both look
  identical from a failed probe, so before re-selecting anything the helper
  asks whether this van has internet at all, by IP literal so the answer never
  depends on DNS. No internet means `offline` and nothing is touched. This is
  the one that matters: the dispatcher hook fires the instant the uplink
  returns, so a probe can fail while the API fetch a moment later succeeds,
  and believing the probe rewrote a perfectly good profile.
- **One instance at a time**, via `flock`. The hook fires per uplink event and
  the timer runs beside it, so several invocations can start within the same
  second — three in two seconds, measured. Two of them reaching the restart
  path raced to delete the same marker and one died on it. A duplicate trigger
  now prints `busy` and exits 0.
- **A cooldown between rebuilds.** The first rebuild always proceeds, so a
  genuine recovery is never slowed; a second one inside the window prints
  `deferred` and leaves the marker, so the next run does it. This is a
  backstop that bounds the damage of a future logic error, not something
  correctness rests on.

Read the outcome from the journal, not by running it by hand:
`sudo journalctl -u 'frey-riseup-renew*'`. One line per run — `unchanged`,
`offline`, `busy`, `deferred`, `rejoined`, `updated` or `reconnected` — and
only the last three mean something actually moved.

Enabling it with no credentials fails the deploy immediately with
instructions, rather than starting an unconfigured tunnel that looks like a
broken stack.

**No published ports, including the torrent listen port.** Behind a venue's
NAT there is no inbound path to forward, so publishing it on the *host* would
open the uplink side for nothing. With the tunnel up the inbound path, if
there is one at all, comes from the provider instead - see
`media_vpn.forwarded_port` under [Download speed](#download-speed).

**Auth is `External`.** Servarr local users cannot be seeded without writing
the app's database, so the *arr UIs are open to anyone on the FreyHub LAN and
the AP passphrase is today's boundary. `External` is also exactly the right
setting for the planned auth module: put Traefik forward-auth in front and
nothing here changes.

**Image tags** are configured in `inventory/group_vars/all/images.yml`. An unattended pull on a campground Wi-Fi
must not be able to hand you a broken stack with no internet left to fix it
with. `scripts/media-check-updates.sh` reports what has moved upstream. Bump
deliberately:

```bash
# Re-pull the pinned tags and recreate what moved, while you still have a
# connection. Needs the explicit flag: a plain deploy never pulls.
ansible-playbook ... --tags media_update -e media_update=true
```

### Restarting Gluetun strands its clients, and nothing reports it

**Restarting Gluetun gives it a new network namespace. Every
`network_mode: service:gluetun` client stays attached to the old one**, which
has no `tun0` and no route out. Only recreating a client moves it, which is
why `restart_vpn_and_clients()` always does both.

This is the single most deceptive fault in the stack, because every check you
would reach for says the system is fine:

| What you check | What it says | Why |
| --- | --- | --- |
| `docker ps` | `Up (healthy)` for all of them | each healthcheck talks to `127.0.0.1` *inside the stale namespace*, and that still answers |
| `docker inspect` | `NetworkMode: container:<id>`, matching Gluetun | a restarted container keeps its ID; only the namespace behind it was replaced |
| Gluetun's own egress | the correct Riseup address | Gluetun is genuinely fine — it is the clients that are elsewhere |
| qBittorrent's API | `last_external_address_v4` still set | a cached value from its last working connection |
| Traefik | **502**, not 404 | the router exists (Gluetun is healthy), it just forwards to a port nothing listens on in that namespace |
| `frey-media-gate` | `qBittorrent login failed - leaving downloads alone` | it reads that 502 and refuses to resume, so every torrent stays stopped |

So the presenting symptom is **nothing downloading, with no error anywhere
that names a cause** — and a 502 from a healthy container sends you to the
middleware and the labels, which are not the problem.

The one honest test is the namespace inode, because it is the only thing that
differs:

```bash
for c in gluetun qbittorrent prowlarr jackett slskd byparr; do
  pid=$(docker inspect -f '{{.State.Pid}}' $c)
  printf '%-12s %s\n' "$c" "$(sudo readlink /proc/$pid/ns/net)"
done
```

Any client whose inode differs from Gluetun's is stranded. Two corroborating
one-liners: `docker exec qbittorrent curl -s --max-time 10 https://ipinfo.io/ip`
fails outright while the same command in `gluetun` succeeds, and
`/api/v2/transfer/info` reads `"connection_status":"disconnected"` with
`"dht_nodes":0`.

The repair never touches the tunnel — recreate only the clients:

```bash
cd /opt/frey/stacks/media_acquisition
sudo docker compose up -d --no-deps --force-recreate qbittorrent prowlarr jackett byparr
```

You should not have to. **Three layers repair this without anyone in the
van**, and they are deliberately independent:

| Layer | Catches it within | Depends on |
| --- | --- | --- |
| `frey-vpn-netns-guard.timer` | ~1 minute | nothing but Docker |
| `frey-riseup-renew` (every run, timer or uplink hook) | ≤1 hour | the Riseup helper running at all |
| `FreyVpnClientsStranded` alert, critical after 10m | notifies | Prometheus + Alertmanager |

`frey-vpn-netns-guard` is the one that matters day to day. It compares the
netns inode of every client against Gluetun's once a minute and recreates
whatever drifted — **only** the drifted ones, because a client already in the
right namespace is working and restarting it would interrupt a download for
nothing. `frey-vpn-netns-guard status` prints the inodes and says who is
stranded.

It watches the **invariant**, not any of the paths that break it, which is the
point: `frey-riseup-renew` was only ever one way for the namespace to change.
A manual `docker restart gluetun`, an OOM kill, a `compose up` that recreates
just the tunnel, or that helper being killed mid-rebuild all strand the
clients with no uplink event to notice.

It takes **the Riseup helper's lock**, not one of its own. That helper
recreates these same services as the last step of a tunnel rebuild, and two
concurrent `compose up --force-recreate` runs against one service is the only
way this guard could do harm. A held lock means stand down and report
`deferred`; the helper finishes the job.

A timer rather than a `docker events` watcher, on purpose: reacting to the
start event would heal in seconds instead of a minute, but it needs a
long-running daemon, and a daemon that dies quietly recreates exactly the
problem this is here to end. A timer has no state to lose — a missed run is
repaired by the next one.

Two metrics land in the textfile directory as `media_vpn_netns.prom`:
`frey_vpn_clients_stranded` and `frey_vpn_netns_guard_repairs_total`. The
first is what the alert reads; a non-zero reading that survives ten minutes
means the **guard** is broken, not that Gluetun restarted — that is normal and
self-healing — and that nothing has downloaded since, which is why it is
critical rather than a warning. A rising repair counter with no alert is the
system working.

`frey-riseup-renew` also repairs it on **every** run including the hourly
timer, and reports `rejoined`. Two separate defects had to be fixed to get
there, and both are worth remembering:

- **The recreate was conditional on the tunnel coming up.** It sat after a
  `raise RuntimeError('VPN did not become healthy')`, so on 2026-12-02 the
  dispatcher hook fired on a bad uplink, Gluetun restarted into a new
  namespace, the tunnel missed the 180s wait, and the exception aborted the
  function before the clients were moved. Gluetun recovered on its own; the
  four clients never did, and sat stranded for two days. Clients in a
  namespace whose tunnel is down recover by themselves — the killswitch holds
  and they get egress when it comes up. Clients in an abandoned namespace are
  a dead end. **So the recreate is unconditional and the health verdict is
  raised afterwards.**
- **`tunnel_is_current()` was asking the wrong question.** It compares
  Gluetun's start time against the profile's mtime, which stayed true
  throughout, so every later run cleared the pending marker and printed
  `unchanged` while the clients sat in a dead namespace. A start time says
  nothing about where the clients are. The namespace check is now a separate,
  unconditional step — the stack repairs the observed state rather than
  trusting the one code path that was supposed to maintain it.

The same shape as the rest of this file: **a setting correct on disk is not
the setting the kernel is running**, and here, a container correct in
`docker inspect` is not a container on the network you think it is.

### The solver leaks browsers until it cannot start one, and nothing reports it

**Byparr leaks a Firefox process every time a page crashes mid-solve.** Its
pid cgroup fills over hours until the kernel refuses the next fork, and from
that moment it can never solve anything again until it is recreated.

Measured 2026-12-08 after sixteen hours up:

| Signal | Reading |
| --- | --- |
| `pids.current` / `pids.max` | **462 of 512** |
| `pids.events` | **`max 138`** — 138 refused forks |
| `memory.peak` vs `mem_limit` | 2148040704 against 2 GiB — pinned at the ceiling |
| `memory.events` | **214366** allocation stalls |
| orphaned `firefox` processes | **3**, the oldest alive 3h34m |

What Byparr logs is `Sandbox: SandboxBroker: thread creation failed
(1 brokers): EAGAIN`, then `Compositor thread not started`, then
`<process did exit: exitCode=null, signal=SIGSEGV>`. What Prowlarr logs is
`500`/`502` from `http://byparr:8191/v1` and
`Page.goto: Target page, context or browser has been closed`.

**None of that names the cause, and the shape of the failure points away from
it.** Only 1337x wears the Cloudflare tag, so only 1337x breaks — which reads
as one flaky public tracker, not as a container at its limits. Byparr has
`traefik.enable=false`, so the proxy never shows it. The healthcheck does go
red eventually, but nothing acted on that.

The cost is not the dead solver. **Prowlarr stamps `disabledTill` at
failure+24h and every failed retry resets the full day**, so each thing that
retried 1337x bought another 24 hours of ban. On the day this was measured
`frey-media-gate`'s revalidation did exactly that three times in five minutes
— from Prowlarr at 14:39, Sonarr at 14:40 and Lidarr at 14:41 — and 1337x,
the biggest audiobook source in this inventory, had been unavailable for over
six hours.

Three changes, in the order they take effect:

- **`pids_limit: 1024`** for Byparr alone, where everything else here gets
  512. Headroom is not the fix, but it buys the hours the guard needs.
- **`BLOCK_MEDIA=true`.** A Cloudflare interstitial is a few KB of HTML and
  JavaScript; images, fonts and video on the page behind it were being
  fetched, decoded and held for nothing. This is the `1g -> 2g` lesson of
  2026-11-17 one level up, and raising the cap again is what this host cannot
  afford — host swap was 2047/2047 MiB full with 148 MiB of RAM free. So the
  work shrinks instead.
- **`frey-vpn-netns-guard` grew a second arm.** It already watched one
  invariant that is cheap to check, invisible to every health signal, and
  repaired by one `compose up --force-recreate` under one lock. This is the
  same shape, so it lives there rather than in a unit of its own:

```bash
frey-vpn-netns-guard status     # now also reports the solver and its pid count
```

  It trips at 80% of `pids_limit` — far above a genuinely busy solver (idle
  Byparr runs 5 threads) and below the 90% at which forks began to fail — or
  on a failing healthcheck, which catches a wedge that is not about pids.
  A stopped Byparr is never started: `frey-media-gate` stops parts of this
  stack on purpose when the van is off-grid. New metrics:
  `frey_solver_wedged` and `frey_solver_repairs_total`.

#### The third arm: memory, because a cap does not kill

The same leak arrives through memory as well, and the two do not always come
together — one browser holding an enormous page fills the cgroup without
filling the pid table, and keeps answering `/docs` in milliseconds, so neither
the pid arm nor the healthcheck sees it.

**`oom_kill 0` is the whole problem.** Measured 2026-12-08, Byparr held 99.5%
of its 2 GiB with **103,589** `max` reclaim events and no kills at all.
Nothing killed it, so `restart: unless-stopped` never applied, and it starved
in place for **seventeen hours**.

And the cost landed on the *host*, not the container. With RAM exhausted and
the only swap device — 2 GiB of **zram**, which is compressed RAM, not disk —
already full, the kernel had nowhere to overflow to and evicted file-backed
pages instead. Those refault on the next touch: **~230 MB/s** of reads, **70%
iowait**, **0% idle**, 12–17 processes blocked. What the van saw was **video
that would not play** — Jellyfin managed 0.12–0.44x realtime on a file it
handles at 0.86x when the host is idle. The symptom appeared in a module that
was not at fault, which is the part worth carrying forward.

So `solver_memory_pct: 97` trips the same recreate — but only after
`solver_memory_checks: 3` **consecutive** checks. That number is the safety
property, not a tuning knob: Byparr is *expected* to reach for its extra GiB
mid-solve, and a real solve was measured at 52–66s, so a single sample proves
nothing. Three checks a minute apart cannot be one solve, and recreating a
merely-busy solver drops that solve — which fails an indexer test, which earns
a 24-hour ban.

The streak advances on the `heal` path only. `status` reports it without
touching it, so running `status` in a loop can never manufacture a repair, and
it is cleared after every recreate so a fresh container cannot inherit it.
Metrics: `frey_solver_at_ceiling_checks` (exported even at 0 — the useful
reading is the trend toward the threshold, visible well before anything else
reports a fault) and `frey_solver_memory_ratio`.

And **the gate no longer tests an indexer whose solver is down.** A test that
cannot pass is not a test, it is a 24-hour ban. The skip is narrow —
everything that does not need the solver still revalidates and still clears
its own backoff — and it is driven from `media_indexers`, the same list that
attaches the tag, so the two cannot disagree.

### Watching the whole request path instead of rediscovering it

`frey-audiobook-pipeline` exports what a request is stuck behind, because
every fault above had a crisp signal nobody was reading:

```bash
frey-audiobook-pipeline status     # print the readings, change nothing
scripts/audiobook-check.sh         # the same ground with detail, from the laptop
```

| Series | Catches |
| --- | --- |
| `frey_media_dirs_unwritable` | the `EACCES` import failure, between deploys |
| `frey_indexer_ban_escalations_total` | a ban deadline being pushed further out — **not** a ban merely existing |
| `frey_audiobook_import_unit_failed` | the import helper failing for real rather than transiently |
| `frey_readmeabook_db_connections_idle` | ReadMeABook's leaked connections filling its fixed pool of 20 |
| `frey_readmeabook_request_errors_recent` | errors from the **last hour**, separately from the stale total |
| `frey_chaptarr_authors_unmonitored` + `frey_chaptarr_wanted_missing` | a request pipeline that cannot search at all |
| `frey_audiobook_collector_success` | the collector itself, since every alert above is an expression over its series |

Six warning-severity alerts sit on these. None is critical: this is not the
gateway, and none of it justifies buzzing a phone at night.

Two distinctions are the whole point, and both were learned expensively. **A
ban that exists is not a ban that is escalating** — an indexer in backoff is
the standing condition of a public-tracker setup, while a deadline that keeps
moving means something is retrying into a fault and buying another 24 hours
each time. And **an error's age matters as much as its existence** — of the
four messages on screen on 2026-12-08, two were six days old and one two days
old, and treating them as live sent the diagnosis to the wrong service twice.

It reports symptoms, not diagnoses. The three most expensive findings that day
needed judgement no collector reproduces: that Chaptarr answers 202 and
silently discards the field you set, that most of those errors were stale, and
that Byparr's 500s were a resource ceiling rather than a flaky tracker.

### Gluetun pins ONE gateway, so failing over is this role's job

**Nothing downloading with `gluetun` reporting `unhealthy` and every gateway
answering is an endpoint that accepts the tunnel and routes nothing.** It is
the third distinct "nothing is downloading" fault in this file, and it looks
like neither of the others: the clients are in the right namespace, the
resolver is fine, the uplink is fine, and the profile is full of healthy
gateways.

Measured on the Pi, 2026-12-10 — thirteen hours, nothing downloaded:

| what was observed | what it seemed to mean |
| --- | --- |
| `gluetun` `Up 10 hours (unhealthy)`, `FailingStreak` 611 | the tunnel is flapping |
| `Peer Connection Initiated`, `Initialization Sequence Completed` | the tunnel is *up* |
| `tun0` holding `10.41.0.2/21`, `10.41.0.1` answering ICMP at 285 ms | traffic is flowing |
| `1.1.1.1:443` and `8.8.8.8:443` both timing out | nothing is flowing |
| all 8 gateways accepting TCP/80 from the host | Riseup is healthy |
| `frey-riseup-renew status` → `unchanged` | the profile is correct |
| host `generate_204` → 204, `https://1.1.1.1` → 301 | the van has internet |

Every one of those readings was true. The gateway completed TLS, pushed a
config, brought the interface up and then forwarded nothing onwards. Gluetun
restarted the VPN **3,499 times** against it, roughly seven times a minute,
and the killswitch held egress shut throughout — which is why a ping inside
the container gives one reply and then `sendto: Operation not permitted`.

**The amplifier is that Gluetun does not use the profile's gateway list.** It
parses `riseup.conf`, takes the FIRST `remote` as its single endpoint and
renders `/etc/openvpn/target.ovpn` with that one line:

```bash
# 24 remotes asked for: eight gateways on three ports
sudo grep -c '^remote ' /opt/frey/appdata/gluetun/riseup.conf          # 24
# one remote actually dialled
docker exec gluetun grep '^remote ' /etc/openvpn/target.ovpn          # 1
```

So the three-port, eight-gateway profile is **not** a fallback chain, and the
comment that said OpenVPN would ride out a dead gateway unaided was wrong.
OpenVPN never sees remotes 2–24; Gluetun's firewall is built around the one
endpoint it extracted, so even if it did they would be killswitched. Every
connection attempt in the log goes to the same `address:port` forever.

**Which makes failing over this role's job, and it now does it.** When the
tunnel has failed its healthcheck `UNHEALTHY_STREAK` times in a row *and the
van has internet*, `frey-riseup-renew` records the endpoint in use as failed,
rewrites the profile with a different `(gateway, port)` first, and rebuilds
the tunnel. The failure memory in `/run/frey-riseup-endpoints.json` is what
makes it converge rather than loop: `rank()` orders by latency, and the
broken gateway was the nearest, so without memory every rewrite re-elects it.
That is exactly what the 13:14 rewrite did on 2026-12-10 — it "fixed" the
profile by pointing it back at the endpoint that had been failing since 10:38.

Four properties worth keeping:

- **The healthcheck is the only honest judge.** Reachability cannot see this
  fault at all, and this file already knew why — a transparent proxy answers
  a TCP handshake it will never carry traffic for. A dead *exit* is the same
  shape one layer further out. So `reachable()` no longer gets to say the
  profile is fine while the tunnel says otherwise.
- **Rotation is paced by `ROTATE_COOLDOWN` (4 min), not `RESTART_COOLDOWN`
  (10 min).** A rebuild normally costs every client a restart, which is why
  that cooldown exists — but while the tunnel is down the clients have no
  route out whatever happens, so rotating is close to free. Eight gateways on
  three ports take about ninety minutes to walk; the first alternative is
  tried within minutes.
- **A penalty expires after six hours.** `89.187.173.174` carried this van's
  traffic at 12:19 and was unusable by 13:14 the same day. Gateways come back.
- **Off-grid never rotates.** With no uplink every endpoint fails alike and
  none of them is at fault; penalising the whole menu would leave the van
  ordered by nothing.

The timer runs every **two minutes** rather than hourly, because rotation
works by trying an endpoint and judging it a few minutes later — the interval
is the step size of the search, and hourly meant a day to walk the list. That
is affordable only because a healthy tunnel settles liveness by itself: the
run is one `docker inspect` and one certificate check, and it probes no
gateway at all unless something is already wrong.

Diagnosis, without a search and without touching the stack:

```bash
# The decisive question, and the one `status` used to dodge
sudo frey-riseup-renew status
#   tunnel:         unhealthy (failing streak 611)
#   endpoint:       51.158.144.32:80
#   verdict:        cannot carry traffic
#   failed recently: ...

# Does anything cross the tunnel, as opposed to reach the gateway?
docker exec gluetun sh -c 'ping -c2 -W3 10.41.0.1; ping -c2 -W3 1.1.1.1'
#   the first answering and the second not IS this fault

# What Gluetun is really dialling, versus what we asked for
docker exec gluetun grep '^remote ' /etc/openvpn/target.ovpn
```

`FreyVpnTunnelCannotConnect` fires critical after 45 minutes of this — about
ten endpoints tried and rejected, which means no endpoint this van can reach
works, not that a gateway died. `FreyVpnEndpointsExhausted` warns when all 24
have failed inside six hours, which points at the venue rather than at Riseup.
Note that the metric is only 1 when the van has internet, so a Pi parked
off-grid never raises either.

### An exit that carries everything except the one host you need

There is a third shape, one layer out again from the dead exit above, and
**nothing in this role can detect it**. The tunnel is genuinely healthy — it
carries `1.1.1.1:443`, `8.8.8.8:443`, ordinary HTTPS and even a Cloudflare
challenge — while packets to **one destination** are dropped on the floor.

Measured 2026-12-21 on endpoint `89.187.173.174:80`:

| From | To | Result |
| --- | --- | --- |
| inside the tunnel | `example.com` | 200 in 1.65 s |
| inside the tunnel | `1337x.to` (Byparr challenge) | solved, 130 s |
| inside the tunnel | `176.97.124.219` (AudioBookBay) | **nothing** — no TCP on 80 or 443, no ICMP, `connect=0.000000` |
| the Pi itself, outside the tunnel | `https://audiobookbay.lu/` | **HTTP 200 in 0.82 s** |

That last row is the whole diagnosis: the site is up, and one hop outside the
tunnel it answers immediately. The exit blackholes it.

Every probe in this file said `healthy`, `verdict: ok`, `failing streak 0`
throughout, and the entire audiobook pipeline had been dead for a fortnight
behind that verdict. AudioBookBay is not quite the only audiobook indexer, but
it is effectively the whole supply: of the 76 grabs ReadMeABook has ever
recorded, **72 came from AudioBookBay**, three from 1337x, one from Knaben and
none from the other four. So losing it loses essentially everything, and the
three indexers that answer promptly answer with nothing. Worse, each
hanging search is recorded by Prowlarr as an indexer failure, and Prowlarr
stamps `disabledTill` at failure + 24 h on **every** retry, so the ban never
expires while anything keeps asking. See "the backfill never searches a banned
indexer" above for the same mechanism from the other end.

**The decisive test is the pair, never one half of it.** Unreachable from
inside the tunnel proves nothing on its own — the site may simply be down.
Reachable from the Pi and unreachable from the tunnel is the only evidence
that the exit is at fault:

```bash
# inside the tunnel (jackett shares gluetun's namespace, and has curl)
docker exec jackett curl -s -o /dev/null -m 30 \
  -w 'tunnel connect=%{time_connect} http=%{http_code}\n' https://audiobookbay.lu/
# the Pi itself, one hop outside it
curl -s -o /dev/null -m 30 \
  -w 'host   connect=%{time_connect} http=%{http_code}\n' https://audiobookbay.lu/
```

`connect=0.000000` from the tunnel and a `200` from the host is this fault.
Note that ICMP settles nothing either way: `176.97.124.219` drops ping from
both sides, so a lost ping is not evidence and `nc -z` is no better.

**The way out is `rotate`.** `rotate()` has always existed but only main()
could reach it, behind `tunnel_is_failing()` — so an endpoint Gluetun calls
healthy could never be left, however badly it behaved. The verb closes that:

```bash
sudo frey-riseup-renew rotate     # -> rotated | offline | incomplete | busy
```

It penalises the endpoint in use, rewrites the profile onto the next
`(gateway, port)` and rebuilds the tunnel and its clients — the same work the
automatic path does, on demand. It deliberately **ignores `ROTATE_COOLDOWN`**:
that cooldown exists to stop the automatic path storming the menu, and a
person naming this verb knows something no probe here can see. It still
refuses off-grid, still refuses an expiring certificate, and still takes the
lock, because two concurrent rebuilds is the one thing the lock prevents.

Re-run the probe pair above after it reports `rotated`. If several exits in a
row blackhole the same host, the destination is blocking the provider's whole
range rather than one gateway misbehaving, and no amount of rotating fixes
that — that is the point to reach for a different indexer.

**That point was reached on 2026-12-22.** A second endpoint, `89.187.173.169`,
blackholed `176.97.124.219` exactly as `.174` had — tested by raw IP so DNS was
excluded — while the Pi still fetched `https://audiobookbay.lu/` in 0.82 s one
hop outside the tunnel. Rotating further is not the answer here.

### The public audiobook supply, and why MyAnonamouse

Two measurements settled what to do about it.

**EBookBay is not an alternative to AudioBookBay — it is the same machine.**
`ebb.la` and `audiobookbay.lu` both resolve to `176.97.124.219`. The obvious
replacement is behind the same blackhole.

**The remaining public indexers carry the catalogue but not this library.** A
Prowlarr search for `Wandering Inn` in category 3030, across every enabled
indexer, returned **nothing** — while a generic `audiobook` query in the same
category returned **161** results (100 from The Pirate Bay, 61 from Knaben).
So the search path works, the audiobook category works, and the niche
progression-fantasy titles this library is made of simply are not on the
general public trackers. Adding another one of those buys nothing.

The answer that does work is `MyAnonamouse`, and it is **parked, commented out
in `media_indexers`** — a private tracker is a standing commitment (an account
with a ratio to keep and a session cookie to keep alive), which was not wanted
yet. It is written down rather than deleted because the measurements above were
expensive and are where any future attempt starts. Three reasons it is the
right answer when it is wanted, in order:

- it is the dedicated audiobook tracker, and carries this genre properly
- it is **reachable through the tunnel** (302 in 0.99 s), unlike the blackholed host
- it is **not behind Cloudflare**, so it needs no Byparr solve — and that
  matters more than it sounds. A solve now takes 45–130 s while ReadMeABook
  1.2.13 allows Prowlarr only 60 s, so every challenged indexer times out
  before it can answer. An unchallenged one is the only kind that currently
  works end to end.

To pick it up: uncomment the entry in `media.yml` and put a session cookie from
MAM's *Preferences → Security → Create a session cookie* into
`vault_media_api_keys.myanonamouse_id`
(`ansible-vault edit inventory/group_vars/all/secrets.yml`), then re-run.
Uncommenting it **without** the cookie is safe and still adds nothing — the
entry carries `secret_field` and stays out of Prowlarr until the credential
exists:

```yaml
- name: MyAnonamouse
  definition: MyAnonamouse
  audiobooks: true
  secret_field: {name: mam_id, secret: myanonamouse_id}
```

The deploy prints which credentialled indexers are waiting and adds none of
them. **No indexer currently uses `secret_field`** — the gate is kept because it
is what makes the parked entry a one-line change rather than a rewrite, and
because it is the right shape for any private tracker added later.

**Holding it back is the whole point, not a convenience.** A private tracker
added without its cookie authenticates as nobody and fails every search — and
Prowlarr re-stamps `disabledTill` at failure + 24 h on each failure, so it is
permanently banned before anyone notices it was never configured. That is the
same ban-that-never-expires mechanism that killed AudioBookBay, reached from
the opposite direction. `myanonamouse_id` is also deliberately **not** in
`media_acquisition.configure.secret_keys`: a missing entry there is filled with
a random 32-hex value, which is right for an API key this stack invents and
actively harmful for a credential only MAM can issue — it would look present,
be sent as a cookie, and fail exactly that way.

`roles/media_acquisition/tests/test_indexer_credentials.py` pins both halves,
reading the expressions out of the task file so a test cannot keep passing
after the task changes: the gate (missing, empty-string and present cookies)
and the field list Prowlarr is POSTed — including that a definition's own
`baseUrl` survives when nothing overrides it, which an earlier draft of the
merge stripped from every indexer at once.

### Making sure what was requested actually arrives

**No *arr ever searches its own back catalogue.** The only recurring
acquisition task any of them runs is RSS Sync, and RSS shows what indexers
publish *now* — it can never surface an episode that aired in 2008. Measured
2026-12-04: **451 monitored episodes missing, 323 with nothing in the download
client, and 420 of the 451 aired over a year earlier.** Merlin was 65 of those
with **zero history records** — added and never searched once. The backlog only
shrank when somebody opened the UI and clicked.

`frey-media-backfill` closes that loop, every 30 minutes, three items a run.
`frey-media-backfill status` says what it would do and which gate is shut.

**Chaptarr was missing from that list until 2026-12-08, which made "I
requested some audiobooks and nothing happened" the expected outcome rather
than a fault.** Books are the worst case for RSS-only acquisition, not the
mildest: an audiobook request is nearly always for a back catalogue title, and
a novel published in 2019 is never in today's feed. So a monitored book with
nothing on disk was searched once when it was added, if at all, and after that
by nothing at all — Chaptarr runs no scheduled search of its own either.

Measured the same day: **four requests had been sitting in AudioBookRequest
since 2026-10-27 and 2026-10-30**, and the same author had since been added to
Chaptarr by hand — which is what someone does when the request front end
quietly does nothing. Worth knowing when reading that symptom: **an author
added through Chaptarr's UI arrives unmonitored**, so it contributes nothing
to `wanted/missing` and the backfill will not see it either. All eight authors
on this instance were in that state. Check it before blaming the indexers:

```bash
# Authors that will never be searched, because nothing is monitoring them
curl -fsS -H "X-Api-Key: $KEY" http://chaptarr:8789/api/v1/author |
  python3 -c 'import json,sys; [print(a["authorName"]) for a in json.load(sys.stdin) if not a["monitored"]]'
```

**The searching is the easy part — the refusal is the feature.** The obvious
implementation, asking each *arr to search everything missing, is the single
most destructive thing available here, and it has already happened by
accident. Prowlarr stamps `disabledTill` at failure + 24h and **every failed
retry resets the full 24 hours**, so searching on a bad link does not just
fail — it locks every indexer out for a day and keeps extending it. On
2026-12-04 one search, run to verify something unrelated, banned all seven
indexers because the uplink had quietly degraded to 33% packet loss.

So nine gates sit in front of the search, and a run that skips is the normal,
correct outcome:

| Gate | Why it earns its place |
| --- | --- |
| `uplink` | connectivity must be `full`. A captive portal answers every probe and resolves nothing useful |
| `metered` | someone's phone hotspot. Only an explicit `yes` counts — NetworkManager guesses `yes (guessed)` for almost every public network |
| `quality` | **loss is the one the ban needed and did not have** — `full` plus a 204 told us nothing while the link sat at 33% loss. RTT is only a backstop against a pathological link, deliberately generous: see [below](#latency-is-a-backstop-not-a-gate) |
| `tunnel` | searches leave through the VPN; no tunnel, no search |
| `dns` | the clients resolve through Gluetun, **not** `frey-media-dns`, so the host resolving perfectly says nothing. When this breaks, .NET raises `SocketException(11)` under `ConnectToTcpHostAsync` — EAI_AGAIN — and every indexer "fails" into an escalating ban. Probed as described [below](#proving-dns-works-inside-the-tunnel) |
| `indexer-banned` | only when **nothing** is usable. Searching with every indexer in backoff returns no results and stamps a fresh failure on each, escalating every ban. One flaky tracker does **not** block: a search skips an indexer Prowlarr has disabled, so it cannot extend that ban — and blocking on "any ban" was measured holding the backlog shut while six of seven indexers were healthy |
| `indexer-health` | **`IndexerSearchCheck` only.** `IndexerStatusCheck`/`IndexerLongTermStatusCheck` mean *some* indexer is down, the standing condition of a public-tracker setup. And `IndexerRssCheck` means no indexer has RSS *sync* enabled — a different capability from search, and this only searches: measured 2026-12-07 blocking the backlog while six of seven indexers were usable and searching fine |
| `queue-full` | piling work onto a client that is already stalling turns downloads into Cleanuparr reaps, and reaps into an exhausted blocklist. Counted in **torrents** (`max_active_torrents`), never in queue records — an *arr queue is per *episode*, and Sonarr was measured reporting 111 records for 14 torrents, so a record-based cap throttles TV at roughly an eighth of its intended value |
| `backoff` | a ban appearing right after our own searches means the gate judged the link wrong. Back off 6h, doubling to 24h |

**It searches whole seasons, not episodes, and that is the single biggest
lever.** Searching per episode is the wrong unit for a back catalogue.
Measured 2026-12-07: 323 missing episodes spanned just **28 (series, season)
groups**, and *not one* was a lone episode — 24 of the 28 were at least 75%
missing and most were a complete season (Scrubs S1–S8, Merlin S1–S5 entire).

| | per episode | per season |
| --- | --- | --- |
| indexer requests for that backlog | 323 | **28** (−91%) |
| runs at three a time | 108 | **10** |
| episodes per successful grab | 1 | **10–25** |
| torrents added to the client | up to 323 | 28 |

Fewer requests matter more than speed here: every incident in this file came
from an indexer request going wrong, and the ban it earns is measured in days.
It also matches how the content exists — old shows are published as packs, and
this library already fills that way, with Sonarr's queue holding 111 episode
records from just 14 torrents. And fewer, larger torrents mean less stall
pressure, so fewer Cleanuparr reaps and less blocklist exhaustion.

A season becomes a pack search once `season_pack_threshold` (0.75) of it is
missing. Below that a pack would re-download episodes already on disk, so the
stragglers are searched individually. Episodes already in the download client
do not count toward the fraction — if most of a season is already coming, a
pack would only duplicate it. Movies and albums have no `season_command` and
are always searched per item.

**Everything wanted eventually gets a turn.** Selection is
never-searched-first, then longest-ago, with a one-week re-search window — so
the backlog rotates instead of the first page being searched forever, which is
the only reason "everything requested is eventually searched" is true rather
than aspirational. The schedule is keyed on whatever was actually searched: a
season pack marks the *season*, so it is not re-requested episode by episode
next run.

**It also releases old blocklist entries**, because otherwise "everything
requested gets downloaded" is false by construction. Every one of the 104
download failures in history read `Manually marked as failed` — Cleanuparr
reaping a download that stalled on a weak uplink. It blocklists the release and
asks for another, and an episode eventually runs out of candidates and can
**never** be grabbed again: Robin Hood was 20 blocklisted of 23 still missing,
The IT Crowd 18 of 21, Zorro 9 of 10. Those releases were never bad — the
transport was. Entries older than a day are released two per run, and the
search pass picks the episode up again.

`media_backfill.prom` carries the backlog, the searches and release counters,
and `frey_backfill_blocked{reason=...}` so the shut gate is visible in Grafana.
`FreyBackfillNotProgressing` warns if nothing has been searched for 48h while
items are still wanted — that is a gate stuck shut, not a gate doing its job.

Tuning lives in `media_acquisition.backfill`. If indexers ever start getting
banned, `max_items_per_run` and `interval` are the first two things to move,
not the quality thresholds. If the backlog is not draining and the gate reads
`queue-full` while the client looks idle, raise `max_active_torrents` — and
check you are reading torrents and not episode records before believing the
number.

### Making indexer search reliable without weakening the tunnel

Searches were coming back empty while every indexer site answered fine from
the host. The cause was DNS inside the VPN namespace, and the fix is three
changes that are **all strictly inside the encrypted tunnel** — nothing moved
to plaintext, nothing bypasses the VPN, the killswitch is untouched.

Measured, as uncached lookups inside the namespace:

| change | failure rate |
| --- | --- |
| (as shipped) | **35%** (7 of 20) |
| three DoT upstreams instead of one | 20% |
| + tolerant healthcheck | **10%** |
| + warmed cache | searches no longer make the uncached lookup at all |

Why it mattered so much: an *arr search resolves five to seven indexer
hostnames, and **one failed lookup reads to it as a failed indexer** — no
results, plus an escalating 24h ban. At 35% per lookup that is ~90% certain
per search.

**1. More than one upstream resolver.** Gluetun ships with `cloudflare`
alone, so a reset TLS handshake to `1.1.1.1:853` had nowhere to retry — and
the journal was full of `renewing dead connection ... read: connection reset
by peer`. `media_acquisition.vpn.dns_upstreams` is now
`cloudflare,quad9,google`. Still DoT, still encrypted, three independent
endpoints.

**2. A healthcheck that does not rebuild the tunnel over a blip.** Every
rebuild flushes Gluetun's DNS cache *and* drops its upstream TLS connections,
so the next lookups fail. Measured: three rebuilds in twelve minutes, every
one of them `restarting VPN because it failed to pass the healthcheck` — not
an OpenVPN disconnect. At the 30s default, a link NetworkManager rated `full`
for only 52 of 82 samples trips it constantly.

`health_initial_wait` is now 120s, with a 60s addition per consecutive failure
and a 20s probe interval. **Tolerance here is the secure direction, not a
trade-off**: while the tunnel is down the killswitch means traffic *stops*
rather than leaking, so patience costs idle time and nothing else. After the
change: **zero** healthcheck rebuilds in ten minutes.

**3. A warm cache, so searches never make the fragile lookup.**
`frey-vpn-dns-warm`, every 3 minutes, resolves the indexer hostnames through
Gluetun's own resolver while the tunnel is healthy. Cached lookups never touch
the upstream — that was visible throughout the diagnosis, with `archive.org`
resolving instantly from cache while every fresh name timed out.

The hostnames are **discovered from Prowlarr**, unioned with
`dns_warm_extra_hosts`, because the names an *arr actually resolves are not
the configured `baseUrl`: the Cardigann definitions call separate API hosts,
and Prowlarr was dying on `apibay.org` and `movies-api.accel.li` while all
seven site hosts resolved from cache. One retry per host, because the first
failure is usually the upstream connection being re-established.
`frey-vpn-dns-warm status` lists what it would warm;
`frey_vpn_dns_warm_hosts` reports how many are held.

**None of this changes the security posture.** Verify it rather than trust it:

```bash
docker inspect gluetun --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | grep -E 'FIREWALL_ENABLED|DNS_UPSTREAM_RESOLVER_TYPE|DNS_KEEP'
docker logs gluetun 2>&1 | grep -i 'firewall.*enabled successfully'
```

Expect the killswitch on, `DNS_UPSTREAM_RESOLVER_TYPE=DoT`, and
`Keep existing nameserver(s): no` — the last one is what guarantees the stack
never falls back to the venue's resolver. Clients resolve via `127.0.0.1`
inside the namespace, which forwards over TLS through the tunnel.

### Latency is a backstop, not a gate

**Average RTT is the wrong statistic for this uplink, and setting it tight
stopped the backlog draining.** Measured over the first 48 hours of
`frey-media-backfill` running unattended — 82 runs, of which only **4**
searched:

| verdict | runs |
| --- | --- |
| `quality` | 33 |
| `uplink` | 30 |
| `dns` | 6 |
| **searched** | **4** |
| `queue-full` / `indexer-banned` / `tunnel` / `indexer-health` | 7 |

`quality` was the biggest single blocker, and almost all of it was latency at
**0% packet loss** — a 400 ms ceiling against a link that routinely averages
more than that.

The reason is jitter, not distance. Thirty pings on 2026-12-07 gave a floor of
**55–114 ms** with `mdev` of **80–268 ms**, producing averages of
167/237/336/358/422/515 ms. The path is short; the average is dragged up by
bufferbloat spikes. An indexer request has a 15–100 s timeout and does not
care. And nothing in the 2026 ban events was caused by latency — they were
**loss** (33%) and **DNS** (EAI_AGAIN).

So `max_packet_loss_pct` (10) is the real gate and `max_rtt_ms` is now 1500,
catching only a link that is pathologically slow rather than merely jittery.
If searches ever do start failing on a slow-but-lossless link, the
post-search ban check backs off on its own — that safety net is what makes a
generous ceiling affordable.

The other 30 refusals were `uplink`, i.e. NetworkManager reporting
connectivity as something other than `full`. That is the van genuinely having
no usable internet for a third of the time, and is not tunable.

Worth knowing: this uplink reports `GENERAL.METERED: yes (guessed)`, so
treating a guess as fact would stop the backfill running at all. Only an
explicit `yes` counts.

### Proving DNS works inside the tunnel

Two things ask this question — `frey-media-backfill` before it searches, and
`frey-media-gate` before it revalidates indexers — and both get it from
`tunnel_dns_is_answering()`, because getting it wrong is expensive in a
specific way.

**Prowlarr's backoff escalates.** It is not a flat 24 hours: each consecutive
failure pushes `disabledTill` further out. Measured 2026-12-05T07:30Z, five
indexers had all failed at 07:24:3x — one minute after `frey-media-gate`
revalidated them — and their bans were spread across **+15 min, +3 h, +6 h,
+24 h and +24 h**. `docker logs prowlarr` gave the cause as
`SocketException(…, 11)` on `apibay.org`: EAI_AGAIN, DNS, not the indexers.
The resolver recovered minutes later and the escalated bans stayed. So the
30-minute revalidation was a **ban amplifier** on an intermittent resolver,
and the backlog could not drain even once the link was fine.

The fix is simply not to test when the resolver cannot answer. The hard part
was finding a probe that tells the truth, and the two obvious ones both lie:

- **A known hostname answers from cache** long after the upstream died.
  `archive.org` resolved while every fresh name timed out, and
  `getent hosts apibay.org` succeeded minutes after Prowlarr had failed on
  precisely that name. This is why the original check — "at least one indexer
  hostname resolves" — passed while searching was impossible: all seven site
  `baseUrl` hosts were cached, and the Cardigann definitions call *different*
  hostnames (`apibay.org`, `movies-api.accel.li`).
- **A reserved TLD is answered locally.** `nslookup x.invalid` returned
  NXDOMAIN instantly in the same window, because the resolver handles reserved
  names itself without ever consulting its upstream.

What works is a **random label under a real domain** —
`frey-dnsprobe-<random>.cloudflare.com`. It cannot be cached and cannot be
answered locally, so it exercises exactly the path a search needs. A working
resolver replies NXDOMAIN, or an address if the domain wildcards; a broken one
times out.

**Read the output, never the exit status.** Real `nslookup` exits non-zero for
NXDOMAIN *and* for a timeout, so an exit-status verdict calls a perfectly
healthy resolver broken. The only names queried are ones that cannot exist,
one per run, and always from inside the tunnel — no venue resolver ever sees
them. `media_acquisition.uplink_gating.dns_probe_domain` changes the domain.

A skipped revalidation deliberately does **not** start the per-service
cooldown: it is a test not attempted rather than a failed one, so the next gate
run retries the moment DNS returns instead of waiting out
`INDEXER_RETRY_SECONDS`.

### The codec policy, and why it is not in Recyclarr

**The Pi 5 has no video encoder**, so every Jellyfin transcode is software and
competes with the gateway for CPU. Which codec a release carries decides
whether a play is free or expensive, and the problem codecs are *not*
treated alike:

| codec | Pi 5 hardware | policy | score |
| --- | --- | --- | --- |
| H.264 | decode | preferred | 0 (wins on the language score alone) |
| HEVC / x265 | **decode works** | penalised, not banned | −200 |
| AV1 | none at all | effectively rejected | −10000 |
| VC-1 | none at all, **and no client direct-plays it** | effectively rejected | −10000 |

HEVC direct-plays to a TV or a Jellyfin app; only browsers cannot take it and
force a transcode. AV1 has no hardware decode here at all. And banning both
would have been actively harmful: measured 2026-12-07, the **only** 1080p
releases of Merlin on the configured indexers were x265 and AV1, so a blanket
reject would have made 65 wanted episodes permanently unobtainable.

**VC-1 is the worst case on this host, and it is worth knowing why.** It is
the one codec that forces *both* a software decode and a software encode on
every client, because nothing decodes it in hardware here and no browser or TV
app will take it. Measured 2026-12-08 on an otherwise **idle** Pi, a 1080p
VC-1 BluRay REMUX transcoded at **0.86x realtime** — 21 fps against the 23.976
the stream needs. While the host was starved of memory the same file managed
**0.12–0.44x**. Below 1.0x there is no buffer depth that hides it: playback
stalls, the viewer seeks, and every seek restarts the transcode from scratch —
eight abandoned transcodes in half an hour, in the one case that reached the
library.

This is the whole reason the policy exists: of 187 files in the library exactly
**one** was VC-1, and it was the first one somebody tried to watch. Rejecting
it costs nothing and bans no release anyone would want. Note that the
`\bVC[-. ]?1\b` pattern is anchored specifically to stay off H.264 — `AVC` and
`AVC-1080p` both contain `VC`, and a looser pattern would quietly reject the
codec the policy most wants.

A VC-1 file already on disk is **not** fixed by any of this; the policy only
governs what gets grabbed next. Worse, Radarr will not replace it on its own:
`Remux-1080p` outranks the `HD-1080p` profile's `Bluray-1080p` cutoff, so a
WEB-DL reads as a downgrade and is refused. Replacing it means deleting the
file, or dropping `Remux-1080p` from the profile — or play it in a client that
decodes VC-1 locally (VLC, Jellyfin Media Player) so Jellyfin streams the file
untouched.

**The arithmetic matters**, because custom format scores are additive with the
language scores and the profile minimum is 0:

```
English (+500) + x265 (-200) =  +300  -> allowed, ranked below H.264
German  (+300) + x265 (-200) =  +100  -> allowed
no language match + x265     =  -200  -> rejected
anything        + AV1        < -9000  -> rejected
anything        + VC-1       < -9000  -> rejected
```

Raising the x265 penalty past the primary language score silently turns a
preference into a ban. That is the one number to be careful with.
`minFormatScore` is deliberately never written by this policy — it belongs to
the language policy, and changing it here would alter that silently.

**Why not Recyclarr.** Same reason as the language policy, and it is worth
being blunt: `profiles.score_overrides` in `defaults/main.yml` has **never
reached either application**. Recyclarr must fetch the TRaSH Guides over the
uplink first, and until 2026-12-07 it had no resolver of its own at all — it
used Docker's embedded DNS, which could not resolve `github.com`, so every
nightly run died with `Could not resolve host` after deleting its own git
cache. Measured that day: Sonarr had **2** custom formats, both from the
language policy, and HEVC and AV1 were accepted as readily as H.264.

The resolver is fixed (`stack_dns()` now covers bazarr, recyclarr and
cleanuparr, which had been missed), and the guides clone succeeds — but
Recyclarr's config in this repo is still written against an **old schema**: it
names include templates like `sonarr-v4-quality-profile-web-1080p` that no
longer exist, and modern templates are self-contained configs keyed by
`trash_id` with `custom_format_groups`. Until that is rewritten, Recyclarr
syncs nothing, which is why the policy lives in
`configure/codecs.yml` and talks only to the two containers.

Verify it without spending an indexer request — `parse` matches custom formats
offline:

```bash
curl -s -G --data-urlencode 'title=Show.S01E01.1080p.AV1-GRP' \
  -H "X-Api-Key: $KEY" http://127.0.0.1:8989/api/v3/parse | jq '.customFormats[].name'
```

## Download Speed

Diagnose in this order. Measured figures below are from 2026-11-09 on a
public venue uplink, and they are what the defaults in
`inventory/group_vars/all/media.yml` are tuned against.

**1. The uplink, before anything else.** Nothing in this role can beat the
radio. Check what the link actually negotiated, not whether it is "connected":

```bash
sudo iw dev wlan1 link        # signal, rx/tx bitrate
curl -o /dev/null -w '%{speed_download} B/s\n' \
  --max-time 30 "https://speed.cloudflare.com/__down?bytes=8000000"
```

`signal: -72 dBm` with `rx bitrate: 13.0 MBit/s MCS 1` delivered 72 KB/s. At
that point the ceiling is physical: park closer, or use a different network.

Two things on the Pi make a weak uplink worse. FreyHub's own AP shares the
2.4 GHz band with the uplink radio, and if `network.wifi.channel` overlaps the
venue's channel the AP's transmitter deafens the uplink's receiver - they are
inches apart. Compare `sudo iw dev wlan0 info` against `wlan1 link` and move
the AP to a non-overlapping channel (1 / 6 / 11) if they collide. Switching
the AP to `band: a` removes the conflict entirely, at the cost of range
through the van body. **Both are `network_gateway` changes, so they arm the
deadman rollback - read `docs/GATEWAY.md` first.**

**2. How far away the VPN exit is.** This dwarfs every qBittorrent setting:

```bash
ping -c 5 <wireguard_endpoint_ip>     # base RTT to the exit
docker exec qbittorrent curl -o /dev/null -w '%{speed_download} B/s\n' \
  --max-time 60 "https://speed.cloudflare.com/__down?bytes=2000000"
```

How much this costs depends on the link underneath it, and the two measurements
are worth knowing apart:

| Uplink | Host | Through the tunnel | Exit cost |
| --- | --- | --- | --- |
| Venue, -72 dBm 2.4 GHz, lossy | 72 KB/s | 11.6 KB/s | ~6x |
| Home, -37 dBm 5 GHz | 1.2 MB/s | 735 KB/s | ~40% |

The same 315 ms exit, an hour apart. A long path costs ~40% on a clean link,
which is the ordinary price of a distant exit - but on a narrow lossy one the
two multiply, because every lost packet now costs a 315 ms recovery and the
window never opens. So a distant exit is a nuisance at home and close to fatal
at a campground. For scale from New Zealand, Australia is ~30 ms and the US
west coast ~150 ms, so 315 ms is most of a planet.

A steady RTT with `mdev` in single-digit milliseconds is genuine distance;
spikes to 1940 ms like the venue produced are a queue filling up, which is
what the overhead limits below are for. BitTorrent suffers more than a single download does, because
per-connection throughput is bounded by window/RTT and that penalty is paid
once per peer. If the two numbers differ by much, move the exit closer before
touching anything else; with `provider: custom` that means repointing
`media_vpn.credentials.wireguard_endpoint`, as `server_countries` is ignored.

**3. Whether peers can reach you.**

```bash
docker exec qbittorrent curl -s -b /tmp/c \
  http://127.0.0.1:8080/api/v2/transfer/info
```

`"connection_status":"firewalled"` with `"dht_nodes":0` means no incoming
connections and no peer discovery. Both recovered on their own once the uplink
was good -- 363 DHT nodes and `"connected"` within minutes, with no config
change -- so treat this as a symptom of steps 1 and 2 before treating it as a
fault of its own. If it persists on a healthy link, the tunnel has no inbound
path: set `media_vpn.forwarded_port` to the port your provider forwards and
the role opens it on the tunnel and makes it qBittorrent's listen port
together, since a forwarded port only helps if the application listens on that
exact number. Confirm with:

```bash
docker exec gluetun iptables -S | grep tun0
```

Many providers, free ones especially, forward nothing. Leave it empty then;
you stay limited to connectable peers, which is a real loss but not a fault.

### "Operation not permitted" on every udp:// tracker

Worth its own note, because the error is thoroughly misleading. It is `EPERM`
-- what the kernel returns to a socket whose packet the local firewall
dropped, so it reads like a deliberate block rather than a network problem,
and the obvious suspects are both innocent:

- **It is not an AAAA fault**, though everything points that way. The tunnel
  really is IPv4-only (`tun0` carries a single /32, no IPv6 route),
  `ip6tables` inside Gluetun really is policy `OUTPUT DROP`, and containers
  in this namespace really do resolve through Gluetun's own DoT server at
  `127.0.0.1` rather than through `frey-media-dns`, so they really do get the
  AAAA records the *arrs have filtered out. All true, and none of it is the
  cause: the same trackers answered normally on a better uplink with that
  configuration untouched.
- **`DNS_BLOCK_IP_PREFIXES` is not the cure.** It reads like an answer filter
  and is not -- measured 2026-11-09, `::/0` drops the whole record rather than
  the IPv6 half, so every dual-stack hostname stopped resolving and the stack
  lost DNS entirely. The test suite asserts it stays out.

What it actually is: `HEALTH_RESTART_VPN=on` means Gluetun tears the tunnel
down and rebuilds it whenever its health check fails, which on a weak uplink
is often. While `tun0` is absent, the `-A OUTPUT -o tun0 -j ACCEPT` rule
matches nothing, the `OUTPUT DROP` policy applies, and every send fails
`EPERM` until the tunnel is back. So it is the uplink reported in the voice of
a firewall. Check Gluetun's log for restart churn before changing anything:

```bash
docker logs --tail 50 gluetun | grep -iE "healthy|unhealthy|restart"
```

`Host not found (authoritative)` on a handful of trackers is unrelated and
usually genuine -- public tracker lists rot, and dead hostnames are normal.

**4. Whether the queue is deadlocked.** A small `max_active_downloads` and
`dont_count_slow_torrents: false` together are a trap, and this role hit it:

```bash
docker exec qbittorrent python3 -c 'import json,collections;print(
  collections.Counter(t["state"] for t in json.load(open("/tmp/t.json"))))'
```

44 torrents in `queuedDL` while the handful of active slots all sit on
`stalledDL`/`metaDL` means dead torrents are holding the slots and nothing
behind them will ever start. qBittorrent counts a stalled torrent as active
unless told not to, so the fewer slots there are, the more easily a few dead
ones block everything. The role sets `dont_count_slow_torrents: true` for
exactly this; if downloads stop dead after a concurrency change, check this
first.

**5. Only now, the torrents themselves.** `stalledDL` with `num_complete: 0`
is a dead torrent and no amount of tuning fixes it. Check that the queue is
not simply starved of sources before changing the connection budget.

**`stalledDL` with a HIGH `num_complete` is the opposite diagnosis**, and it
is the one that actually recurs here. The swarm is fine and this stack cannot
reach it, which means the connection budget, not the torrent. Measured
2026-11-19: 95 of 100 global slots in use, the 13 moving torrents holding 89
of them and the 17 stalled ones holding six between them, while their trackers
answered normally and offered up to 157 seeds. Sum the connected peers and
compare against the cap before concluding anything:

```bash
docker exec qbittorrent sh -c 'curl -fsS \
  "http://127.0.0.1:8080/api/v2/torrents/info" > /tmp/all.json'
docker exec qbittorrent python3 -c 'import json;d=json.load(open("/tmp/all.json"));
print(sum((t.get("num_leechs") or 0)+(t.get("num_seeds") or 0) for t in d))'
```

At or near `media_qbittorrent_max_connections` the cap is the fault. Note that
qBittorrent is outbound-only here — Riseup offers no port forwarding, so
`media_vpn.forwarded_port` is empty and no peer can dial us — which makes the
outbound budget the only way to reach a swarm.

Two separate mechanisms clear these, and they catch different faults:

| Fault | Mechanism | Bar |
| --- | --- | --- |
| Swarm has NO seeders | `download_cleaner.dead_torrents` + seeding rule | 24h of zero seeders, complete torrents only |
| Swarm is alive, unreachable | `queue_cleaner.stall_rule` | 12h of zero progress, any completion % |

The stalled rule is what covers an incomplete torrent, which the dead-torrent
reaper never sees: that reaper evaluates only COMPLETE torrents, and requires
zero seeders, so a 20%-complete torrent with 12 seeds it cannot reach resets
its strikes forever and is never tagged. Before the rule existed, 16 such
torrents had been wedged for 11 to 17 days. Striking one hands the release
back to the *arr, which blocklists it and searches for a replacement.

## Known Gaps

- **Bazarr subtitle providers and language profiles** live in its database,
  not its config file, so they are a one-time UI step. They matter most for
  the last-resort grab that is in neither preferred language.
- **Jellyfin's audio track** is a per-user playback setting, not a server one,
  so it cannot be set from here. A dual-audio file plays whichever track the
  release tagged default until "Play default audio track regardless of
  language" is unticked. The deploy's closing message spells it out.
- **Private indexers** need your own tracker credentials, so they are added in
  Prowlarr's UI. Public ones are declared in `media_indexers`.
- **Library DNS:** Seerr uses `frey-media-dns` when acquisition and its resolver
  are enabled, so its external lookups follow uplink changes. With acquisition
  disabled it uses Docker's default DNS. Jellyfin still uses Docker's default.
- **Byparr's proxy test fails by design.** It implements no `sessions.*`
  commands, which is what Prowlarr's test button calls, so it answers `502`
  and Prowlarr logs `Proxy validation failed` on every health check while
  solving works correctly. Judge it by `docker logs byparr`.
- **Lidarr** depends on an upstream metadata server that has been unreliable
  through 2026; adding artists and imports break periodically. Not a
  configuration problem.
