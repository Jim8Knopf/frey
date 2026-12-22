# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Frey is an Ansible project that configures one Raspberry Pi 5 as a self-contained
private network in a van. There is no application code — the deliverable is the
state of a single host. `AGENTS.md` holds the style and PR conventions; this file
covers the architecture and the traps.

## The constraint that shapes everything

**The Pi has no Ethernet port and no console. Both ways in are radios.** A change
that breaks networking or SSH does not degrade the system, it bricks it until
someone physically drives to it. This is why:

- Changes to the AP radio arm a deadman rollback timer before touching it, and
  disarm it only after verifying the interface took `10.20.0.1`
  (`roles/network_gateway`, `docs/GATEWAY.md`).
- The admin laptop is whitelisted out of every SSH rate limit, penalty and ban
  (`frey.trusted_devices` in `inventory/group_vars/all/main.yml`,
  `docs/SSH_ACCESS.md`). That hole is deliberate and load-bearing — OpenSSH 9.8+
  `PerSourcePenalties` locked the Pi out once already, triggered by ordinary
  bursts of `ansible-playbook` runs, with no log line naming a cause.
- Treat anything touching `network_gateway`, `security_baseline`, sshd config or
  firewall rules as high-risk. The `ssh-connection-guardian` and
  `network-architecture-expert` agents exist for exactly these.

## Commands

```bash
ansible-galaxy install -r requirements.yml                      # collections, first run only
ansible-playbook playbooks/site.yml                             # full deploy
ansible-playbook playbooks/site.yml --tags media                # one module
ansible-playbook playbooks/site.yml --check --diff              # dry run
ansible-playbook playbooks/site.yml -e frey_host=10.20.0.5      # reach the Pi at another address
ansible-vault edit inventory/group_vars/all/secrets.yml         # secrets
```

`ansible.cfg` sets the inventory and `vault_password_file`, so neither
`-i inventory/hosts.yml` nor `--vault-password-file .vault_pass` is needed — the
README and docs still spell both out, which is why you see them everywhere.

Default target is `10.20.0.1`, the FreyHub AP address, because it is the only
address that never changes. Reaching the Pi over its public-WiFi uplink needs
`-e frey_host=<uplink-address>`.

### Verification scripts

There is no lint config, and `ansible-lint` and `yamllint` are not installed.
There IS CI: `.github/workflows/checks.yml` runs on every push and pull
request and covers everything that does not need the Pi — `--syntax-check` on
both playbooks, `scripts/check-repository-files.py`, `bash -n` and
`shellcheck` over every shell script and git hook, the two offline test
scripts, the vault hook's own regression tests, and every `test_*.py` under
`tests/` and `roles/*/tests/`. Run it locally before pushing and nothing in
it will surprise you.

What CI cannot do is reach the van. These scripts are that half of the test
suite, and they are the ones that decide whether a change actually worked.
Run from the repo root on a machine that can reach the Pi:

```bash
scripts/monitoring-check.sh            # every target up, rules loaded, collectors fresh
scripts/monitoring-check.sh --test     # prove a notification reaches the phone
scripts/identity-check.sh              # assert SSO is actually enforcing
scripts/audiobook-check.sh             # why a requested audiobook has not arrived
scripts/backup-check.sh                # restores a database and proves it opens
scripts/media-check-updates.sh         # pinned image versions vs upstream (needs internet)
scripts/test-portal-logic.py           # captive-portal accept logic, offline
scripts/test-media-dns-upstream.py     # media resolver upstream selection, offline
git-hooks/test-pre-commit.sh           # regression tests for the vault hook
```

The real acceptance test for any change is: **run it twice and the second run
reports 0 changed.** Then run the matching check script — "the container is up"
is not evidence the thing works, which is the whole point of those scripts.

### Agent-session gotchas

- **Redirect ansible output to a file.** In this environment `ansible-playbook`
  runs die immediately unless stdout and stderr go to a file:
  `ansible-playbook playbooks/site.yml > /tmp/deploy.log 2>&1`, then read the log.
- **`--list-tags` is useless here.** It reports only `always`, because tags are
  attached dynamically by `include_role ... apply:`. Read the real tag list from
  `frey.modules.available` in `inventory/group_vars/all/main.yml` and the
  `tags:` lines inside each role.
- **`gh` is not installed.** `gh pr create` exits 127. Push the branch and hand
  over the GitHub compare URL instead.
- **`new` is the working main branch**, not `main`. `origin/main` is the previous
  stack. Base branches on `new` and open PRs with `--base new`. A fresh worktree
  defaults to `origin/main`, so `git reset --hard new` right after creating one.
- **Name branches `<type>/<slug>`** with a Conventional Commits type, matching the
  commit convention: `feat/identity-sso`, `fix/journald-volatile`,
  `docs/claude-md`. The `worktree-*` and `claude/*` branches in the history are
  tooling artifacts, not the convention. EnterWorktree always names its branch
  `worktree-<name>` and that cannot be configured, so rename it immediately —
  `git branch -m <type>/<slug>` — before the first push.
- **In a worktree, `.vault_pass` is absent** (it is gitignored, so it is not
  cloned in). Ansible runs and the vault pre-commit hook both fail there. Copy it
  in `chmod 600`, or run ansible from the main checkout. Either way, never
  `git add -A` in a worktree — vault auto-encryption cannot protect you.

## Architecture

### The module registry

`playbooks/site.yml` is ~30 lines and knows nothing about any service. It asserts
every enabled module is registered, then loops `frey.modules.enabled`, including
`frey.modules.available[<module>].role` with that module's tags applied.

So **`inventory/group_vars/all/main.yml` is the control plane**: enabling,
disabling and reordering modules all happen there, not in the playbook.

**Module order in `frey.modules.enabled` is load-bearing**, and the file explains
each dependency inline. The chain:

```
network_gateway → rpi_nvme → service_proxy → security_baseline
  → frey_pki        (issues the cert Traefik serves; no HTTPS → no OIDC)
  → identity        (creates authelia@file; a router naming an unknown
                     middleware is DROPPED, so the service 404s with a
                     perfectly healthy container)
  → silverbullet → immich
  → media_acquisition → media_library   (acquisition generates the *arr API
                                         keys library wires Seerr to)
  → wifi_portal → dashy
  → monitoring      (metrics, logs, alerts, Grafana and optional Dockge)
```

Adding a module: role + `defaults/main.yml` + `tasks/main.yml` + `README.md`,
then register it in `available` and list it in `enabled`. See
`docs/ADDING_MODULES.md`.

**`local_ai` is retired (2026-12-08) but still registered in `available`.** It
held 3.85 GiB resident plus all 2 GiB of the host's zram swap while having
served zero requests in its entire life, and having no swap headroom is what
let one leaking container escalate into a host-wide I/O stall that made video
unplayable. Re-enabling it is one line in `enabled` — don't, without
re-measuring host memory first. Its `identity_services` entries are left in
place deliberately: they are inert while nothing serves those hostnames, and
keeping them makes restoring it a one-line change. It still asserts its own
entry there, so if it ever comes back the identity key and the role name must
be renamed together.

**De-registering a module stops it DEPLOYING, not RUNNING.** The role stops
executing, so nothing tears down what the last deploy created and the
containers keep their restart policy forever — the same orphan trap
`roles/local_ai` already documents for its individual components, one level
up. Teardown is a separate one-shot playbook, `playbooks/local_ai_retire.yml`,
idempotent and safe to re-run — and worth re-running once after the next
monitoring deploy, which is when the `ai_observe` network finally has nothing
attached.

### Where variables belong

| Location | Holds |
| --- | --- |
| `roles/<m>/defaults/main.yml` | everything specific to that module — the default home |
| `inventory/group_vars/all/main.yml` | module registry, and only choices *two or more* modules must agree on |
| `.../{network,system,security,proxy,media,identity,monitoring}.yml` | operational settings by responsibility |
| `.../images.yml` | all pinned image versions |
| `.../secrets.yml` | vault ciphertext, nothing else |

Two subtleties that have bitten:

- **A role's defaults are only in scope while that role runs.** Anything one
  module must read from another (`frey.pki_public_dir`,
  `service_proxy.traefik.metrics`) is therefore declared in inventory group_vars as well,
  with a comment saying why. Don't "clean up" those apparent duplicates.
- **`hash_behaviour = merge` in `ansible.cfg` is what lets inventory group_vars set some
  nested keys and inherit the rest** from role defaults. It is deprecated in
  ansible-core; `security_baseline.ssh` is spelled out in full rather than
  relying on the merge, because a half-rendered sshd drop-in is the one failure
  that cannot be fixed remotely.
- `group_vars/` must stay beside `inventory/`. A copy at the repo root is
  silently ignored when running `playbooks/site.yml`.

### Networking

Two radios, deliberately assigned:

| Role | Interface | Why |
| --- | --- | --- |
| FreyHub AP, `10.20.0.1/24` | `wlan0` built-in Broadcom | the critical always-on service gets the soldered-down radio with the best AP driver |
| Public WiFi uplink | `wlan1` Realtek USB | expendable; losing it costs internet, never FreyHub |

Swapping the two `interface:` lines in `network.yml` swaps the roles — nothing else
hardcodes a radio. **FreyHub must serve clients fully with no uplink present**;
nothing below the Pi may depend on internet. dnsmasq resolves `frey` and
everything under it, at any depth, to the Pi, answered locally.

The firewall's allow rules are scoped per-interface with default-deny INPUT, so
a packet from a Docker bridge to the host matches nothing and is dropped. That is
why nothing in `monitoring` reaches the host by address — no host-networked
exporter, no probe of `https://10.20.0.1`. Everything is container-to-container.

### Service access, and the `hub` label

Services live at **`<name>.hub.frey`**, served over HTTPS with the Frey CA
certificate. `<name>.frey` still resolves and permanently redirects there, via the
`to-canonical` middleware in `roles/service_proxy/templates/traefik-dynamic.yml.j2`.

That extra label is not decoration. Authelia's session cookie needs a domain
containing a period, and under the Public Suffix List's default rule a bare
unknown TLD is itself a public suffix — so `Set-Cookie; Domain=frey` is refused
and forward auth would log in and then redirect-loop forever. `hub.frey` has a
period, is not a public suffix, and covers every service.

Adding a web service needs **no DNS change**: join the `frey_proxy` Docker
network and add Traefik labels. Each service gets three routers (canonical HTTPS,
legacy `.frey` redirect, plain HTTP) — copy the `proxy_labels` macro from
`roles/media_acquisition/templates/docker-compose.yml.j2` rather than writing
them out; it reads `identity_protect` and emits all three correctly.

A protected service **cannot** be served over plain HTTP (the session cookie is
`Secure`). Unprotected ones deliberately keep answering HTTP so televisions and
consoles — which cannot install a private CA — keep working. That is why
Jellyfin, Audiobookshelf and Seerr are on plain HTTP on purpose.

### Identity

LLDAP is the directory, Authelia the login page and OIDC provider.
`inventory/group_vars/all/identity.yml` is the only file normally edited: add a
person to `identity_users`, protect a service with one entry in
`identity_services` (`forward_auth` needs nothing from the app; `oidc` means the
app logs in against Authelia itself).

The bottom of that file derives `identity_protect` and `identity_hostnames`.
**Those two flat lists are the entire interface other modules use** — they never
reach into `roles/identity/`, which is what lets the media stack still deploy
correctly with identity switched off: the lists resolve empty and every router
stays on plain HTTP. Preserve that boundary.

### Media

Split along the line that matters in a van:

- `media_library` — Jellyfin, Audiobookshelf, Seerr. Works with **no internet at
  all**. This is the half that matters parked off-grid.
- `media_acquisition` — the *arrs and qBittorrent. Needs an uplink and pauses
  itself when there isn't one, including behind a captive portal, which looks
  online to an application but is not.

Both mount one `/opt/frey/data` tree at the same path in every container, which
is what makes an import a hardlink rather than a copy. The internal container
network (`172.28.0.0/16`) must never overlap FreyHub's `10.20.0.0/24` — the
archived role used `10.20.0.0/24` here, which would have blackholed the AP.

**Every *arr failing at once is a DNS fault, not an application one.** The
stack resolves through its own dnsmasq (`frey-media-dns`), which prefers public
upstreams on purpose. Networks that block outbound port 53 — libraries,
schools, hotels — leave it with nowhere to forward, and the giveaway is that
the *host* still resolves perfectly, because NetworkManager gave it the
network's own resolver. `frey-media-dns-upstream` falls back to that resolver
while ours are unreachable; `frey-media-dns-upstream status` says which set is
live. Don't go reading Prowlarr's logs until that says `preferred` or `uplink`.

**Nothing downloading with every container `Up (healthy)` is the Gluetun
namespace trap.** Restarting Gluetun gives it a *new* network namespace while
every `network_mode: service:gluetun` client stays in the old one — no `tun0`,
no route out. Only recreating a client moves it. Nothing reports this: the
healthchecks pass because they talk to `127.0.0.1` inside the stale namespace,
`docker inspect` still shows `container:<id>` matching (the ID survives a
restart, only the namespace behind it changed), Traefik answers **502 not 404**
because the router does exist, and `frey-media-gate` reads that 502 as
`qBittorrent login failed` and refuses to resume — so every torrent stays
stopped. The one honest test is the inode:
`sudo readlink /proc/$(docker inspect -f '{{.State.Pid}}' <name>)/ns/net`,
compared against Gluetun's. Repair with
`docker compose up -d --no-deps --force-recreate qbittorrent prowlarr jackett byparr`.
It caused a two-day outage on 2026-12-02 because the recreate sat *after* a
`raise` that fired when the tunnel missed its 180s health wait. **Three
independent layers now repair it unattended**: `frey-vpn-netns-guard.timer`
(~1 min, depends on nothing but Docker — `frey-vpn-netns-guard status` shows
the inodes), `frey-riseup-renew` on every run (≤1 h, reports `rejoined`), and
the critical `FreyVpnClientsStranded` alert after 10 minutes, which means the
*guard* is broken rather than that Gluetun restarted. The guard shares the
Riseup helper's lock, because two concurrent `compose up --force-recreate`
runs on one service is the only way it could do harm. The helper's timer now
runs every **2 min**, not hourly. See `roles/media_acquisition/README.md`.

**Nothing downloading with Gluetun `unhealthy` while every gateway answers is
a dead *exit*, not a dead gateway.** A Riseup endpoint can complete TLS, push
a config, bring `tun0` up and answer ICMP on its own tunnel address while
forwarding nothing onwards. On 2026-12-10 that cost thirteen hours and 3,499
VPN restarts against one endpoint, with `generate_204` answering 204 on the
host throughout. **Gluetun does not fail over**: it parses `riseup.conf`,
takes the FIRST `remote` as its only endpoint and renders
`/etc/openvpn/target.ovpn` with that one line, so a 24-remote profile dials
one `address:port` forever and the other 23 are a menu, not a fallback chain
(`docker exec gluetun grep '^remote ' /etc/openvpn/target.ovpn` is the proof).
Failing over is therefore `frey-riseup-renew`'s job, and it now rotates to
another `(gateway, port)` whenever the healthcheck fails `UNHEALTHY_STREAK`
times **and** the van has internet — never off-grid, where every endpoint
fails alike. It remembers failures for 6 h in `/run/frey-riseup-endpoints.json`,
because `rank()` orders by latency and the broken gateway was the nearest, so
without that memory every rewrite re-elects it — which is exactly what the
13:14 rewrite did that day. **Reachability cannot see this fault**: all eight
gateways accepted TCP/80 the whole time, which is the same "a reachable port
is not a usable transport" trap as the port-80 proxy, one layer further out.
`frey-riseup-renew status` now answers it directly (it used to run a full pass
and print `unchanged`, which was true of the profile and silent about the
tunnel), and `FreyVpnTunnelCannotConnect` fires critical after 45 min.

**Nothing in any *arr searches its own back catalogue**, so a missing-episode
backlog never shrinks on its own: RSS Sync only shows what indexers publish
*now*. `frey-media-backfill` drains it, three items every 30 minutes, and
`frey-media-backfill status` names the gate that is shut. **Never "just search
everything missing"** — Prowlarr stamps `disabledTill` at failure+24h and every
failed retry resets the full day — and **escalates** it (+15min, +3h, +6h,
+24h, +24h across five indexers on 2026-12-05), so one search on a lossy link
banned all seven on 2026-12-04. That is why nine gates (uplink, metered,
loss/RTT, tunnel, DNS *inside the tunnel*, existing bans, *arr indexer health,
queue saturation, backoff) sit in front of it and a skipped run is the normal
outcome. It also releases old blocklist entries, because Cleanuparr's reap loop
otherwise exhausts every candidate release for an episode and it can never be
grabbed again.

**Before testing an indexer, prove the tunnel's resolver answers.** Both
`frey-media-backfill` and `frey-media-gate`'s revalidation do, via
`tunnel_dns_is_answering()`, because revalidating into a dead resolver is what
escalated those bans — and the resolver is intermittent. The probe must be a
**random label under a real domain** (`frey-dnsprobe-<rand>.cloudflare.com`):
a known hostname answers from **cache** long after the upstream died
(`archive.org` resolved while every fresh name timed out, and
`getent hosts apibay.org` succeeded minutes after Prowlarr failed on that very
name), and a reserved TLD like `.invalid` is answered **locally** without ever
consulting the upstream. Read the **output**, not the exit status — `nslookup`
exits non-zero for NXDOMAIN as well as for a timeout.

**An audiobook request crosses five services, and a fault in any of them is
invisible.** Four sat unfulfilled from 27 October to 8 December 2026 because
each fault looked like nothing: Byparr's pid cgroup refused forks so the only
Cloudflare-tagged indexer failed every check; the gate's revalidation then
re-banned it every retry, because Prowlarr resets `disabledTill` to
failure+24h on each failure — **a ban that exists is normal here, a ban whose
deadline keeps moving is the fault**; 130 directories in the shared media tree
were root-owned without group write, so imports died with `EACCES`; and all
eight Chaptarr authors were unmonitored, which makes `wanted/missing` 0 and
means nothing is ever searched. `frey-audiobook-pipeline` now exports all of
that (`frey-audiobook-pipeline status`), with `scripts/audiobook-check.sh` as
the on-demand half. **Read the AGE of an error, not just its existence** — two
of the four messages on screen that day were six days stale, and reading them
as current sent the diagnosis to the wrong service twice.

**Chaptarr's image ships no `curl`,** only GNU wget — which is why its
healthcheck is disabled, and why anything talking to it over
`docker exec curl` exits 127 and fails *silently*: the caller reads it as "the
app is not answering" and skips it. That is how `chaptarr` sat in
`backfill.services` doing nothing. Use the curl-or-wget form the backfill and
the collector both carry.

**The Pi 5 has no hardware video encoder.** Every transcode is software and
competes with the gateway for CPU, so quality profiles chase direct play
(H.264 + AAC, 1080p, reject 2160p/HDR-only/AV1/VC-1) rather than relying on
transcoding. Don't "improve" the profiles toward higher quality without
accounting for that.

**VC-1 is the one codec that cannot be streamed from this host at all**, and
it is a hard reject for that reason. Nothing decodes it in hardware here and
no browser or TV app direct-plays it, so it forces a software decode *and* a
software encode. Measured 2026-12-08 on an **idle** Pi, a 1080p VC-1 REMUX
transcoded at **0.86x realtime** — 21 fps against the 23.976 needed. Below
1.0x nothing hides it, and every seek restarts the transcode. HEVC is
penalised rather than banned because the Pi 5 *does* decode it in hardware;
don't ban them alike. A VC-1 file already on disk is not fixed by the policy,
and Radarr won't replace it either — `Remux-1080p` outranks the `HD-1080p`
profile's `Bluray-1080p` cutoff, so a WEB-DL reads as a downgrade and is
refused. Delete the file, drop `Remux-1080p` from the profile, or play it in
VLC / Jellyfin Media Player, which decode it locally so Jellyfin streams the
file untouched.

**"Video is not smooth" is often not a media fault at all.** The same symptom
is what host memory exhaustion looks like from the sofa — see the solver
starvation trap under Monitoring. Check `free -m`, iowait and
`docker ps | grep unhealthy` before touching anything in the media stack.

**A file that needs transcoding is a file that cannot be watched**, so
`frey-transcode` converts those once, offline, and every later play is a
direct play. It runs ffmpeg *inside the jellyfin container* — not because that
is convenient but because the container is capped at 2.0 of 4 cores, so a
three-hour encode structurally cannot starve the gateway. It runs on the Pi
rather than a laptop because the 2.4 GHz link is slower than the slow CPU:
28 GB each way at ~35 Mbit/s costs more than encoding at 0.8x realtime does.
`veryfast` is measured-best here (`medium` is 2.2x slower and produced a
*bigger* file). It unmonitors the movie in Radarr **before** encoding, because
a monitored movie whose file has dropped below the profile cutoff is one RSS
run away from re-downloading the 28 GB original. Timer ships disabled; see
`roles/media_library/README.md`.

**A tool that has been deployed for two weeks is not a tool that has run.**
`frey-transcode` shipped on 2026-12-08, reported `gates: clear`, and the one
file it existed for was still VC-1 on 2026-12-21 — Jellyfin logged six
abandoned transcodes of it at 0.885x the night before. Three separate faults
were waiting for the first live run, and none of them is visible from
`status` or `--dry-run`:

- **`--only` is how you convert the film somebody is waiting for.** The scan
  returns the library in `os.walk` order and `max_per_run` is 1, so a bare
  `run` converts whichever file the walk reached first — which was a different
  film, three runs and ~8 hours away from this one.
- **The library is mounted read-only in jellyfin**, so an encode aimed beside
  the original dies on `Error opening output … Read-only file system` the
  instant ffmpeg opens it. It is staged in `/transcodes` instead — read-write,
  same filesystem, so the swap is still two renames.
- **Run by hand, the Radarr guard was inert.** The key lives in an
  `EnvironmentFile` that only the systemd unit loads, and an empty key read
  downstream as "Radarr does not know this movie". It now reads that file
  itself and **refuses** without a key. Related: `--tags transcode` used to
  overwrite that file with an *empty* key, because `media_secrets` is built by
  tasks that did not carry the tag — a green `changed=1` that disarmed the
  guard. **Any template rendering a secret behind `| default('')` can do
  this**; the task now refuses to write an empty value at all.

And a fourth, found only by letting the conversion finish: **CRF promises
nothing about bitrate.** Half the candidate rule is "this bitrate is above
what the AP carries", and a 245-minute CRF 20 encode of LOTR 1978 produced
**15.1 Mbps** against a 4.5 Mbps estimate — fixing the codec and leaving the
bandwidth problem one notch under the threshold that had selected the file.
1978 hand-drawn animation is full of grain, and grain is the most expensive
thing there is at a fixed quality target. `max_output_mbps` now applies VBV,
and because a converted file is never re-converted automatically, one that
*misses* the target is reported (`status`, `frey_transcode_over_budget`)
rather than silently dropped from the scan. Calibrate against what actually
plays here: 3.2 Mbps (Fellowship) to 8.2 Mbps (Rings of Power) are watched
through without complaint, so the re-encode targeted that band and landed at
6.7 Mbps.

**Jellyfin picks the new file up on its own** — `EnableRealtimeMonitor` plus
two renames in a watched directory gave a refresh 55 s after the swap, with
`MovieMetadataService: File changed, pruning extracted data`. That re-probe is
load-bearing: Jellyfin decides whether to transcode from its *cached*
`MediaStreams`, so without it the server keeps believing the file is VC-1.

### Monitoring

Four independently switchable layers: metrics (Prometheus, node-exporter,
cAdvisor, blackbox), alerting (Alertmanager + a notification relay), logs (Loki,
Alloy), and Grafana — which is purely a viewer, so disabling it loses no data and
stops no alert.

The relay is what the van makes necessary: Alertmanager drops a notification it
cannot deliver, so the relay holds undelivered alerts on disk with the time they
really fired and flushes them with a summary when an uplink appears.

Everything the Pi knows about itself that no exporter reports — throttling,
under-voltage, PMIC rail power, NVMe SMART, AP clients, DHCP leases, DNS, NAT,
container state — arrives through node-exporter's textfile directory, written by
a systemd timer on the host. **Anything writing a `.prom` file into
`/opt/frey/metrics/textfile/` becomes a monitored metric on the same terms**;
that is the seam for future van sensors.

Two severities only: `critical` buzzes, `warning` arrives silently.

**A container starving against its memory cap is worse than one that dies, and
it is reported only as a warning.** On 2026-12-08 Byparr held 99.5% of its
2 GiB cap with 103,589 `max` reclaim events in `memory.events` — and
`oom_kill 0`. Nothing killed it, so `restart: unless-stopped` never applied
and it starved in place for 17 hours.

The cap bounds the container and nothing else, so the damage is global: **the
host's only swap device is 2 GiB of zram, which is compressed RAM, not disk.**
Once it is full there is no overflow left, so the kernel evicts file-backed
pages and they refault immediately — ~230 MB/s of reads, 70% iowait, 0% idle,
12–17 processes blocked. What this looks like to a user is **video that will
not play**, in a module that is not at fault.

Three things to carry forward:

- **`FreyContainerUnhealthy` detected it correctly and silently.** It is a
  warning, so nothing buzzed. Detection was never the gap; acting on it was.
  `frey-vpn-netns-guard`'s solver arm now repairs it unattended, on pids,
  memory or health — see `roles/media_acquisition/README.md`.
- **Judge a cap by `memory.peak` and `memory.events`, never by idle
  `docker stats`.** `oom_kill 0` beside a large `max` count is the signature of
  starvation rather than of a healthy limit.
- **Swap being full is not itself the alert-worthy state — having no headroom
  is.** Re-measure host memory after *any* module lands; the previous
  rightsizing was undone by other containers growing around it.

**Unsafe shutdowns are the live hardware concern on this van** — the NVMe's own
count of times power was cut rather than halted. Every one is a chance of SQLite
corruption across the *arrs, Jellyfin and LLDAP. `FreyUnsafeShutdown` and
`Frey5vRailLow` are both critical. When something is behaving strangely, check
that count before blaming software.

The drive leaves the PCIe bus (`controller is down; CSTS=0xffffffff`) and the
host **wedges rather than crashes**, so nothing reboots and only the button
recovers it. **This is NOT fixed, and APST was not the cause** — an earlier
version of this file said both. It recurred on 2026-11-01 with APST confirmed
off at the controller (`APSTE: Disabled`), producing eight resets in twelve
minutes with `I/O Error (sct 0x3 / sc 0x71)` — *transient transport error* —
while SMART stayed immaculate. It is the PCIe link, not the NAND, not heat and
not power. The kernel's `faulty power saving mode` line is boilerplate on every
reset, not a diagnosis; it misled this twice. `roles/rpi_nvme/README.md` holds
the cure ladder, which is **not exhausted** — `pcie_aspm=off`/`pcie_port_pm=off`
and PCIe Gen 1 only took effect on 2026-11-01 and have never faced a fault, and
disabling the host memory buffer is still held in reserve. Change one at a time;
hardware (reseat the FFC ribbon, then the drive) comes after those.

Note the shape of the trap: `pciex1_gen=1` sat in `config.txt` for a day while
every boot still trained at 5 GT/s, because the Pi had not rebooted. **A setting
correct on disk is not a setting the kernel is running**, which is why APST, the
panic sysctls and the ext4 error behaviour are all exported as metrics with
alerts. Three traps worth carrying forward:

- **A wedged Pi that answers ping but refuses SSH is not a lockout.** `sshd`
  cannot read `authorized_keys` off a dead disk, so it fails authentication with
  `Permission denied (publickey)` — which reads exactly like the
  `PerSourcePenalties` problem in `docs/SSH_ACCESS.md` and sends you to the
  wrong page. Check whether the journal has stopped before concluding anything.
- **An empty journal after a freeze is evidence, not a gap.** The journal lives
  on the disk that disappeared, so the kernel's complaint never reached it.
  Loki has it, because it was shipped off-host before the wedge.
- **Read the boot that died, not the one you are in.** `journalctl --list-boots`
  and then `-b -2` — after a power cycle the wedge is two boots back, and `-b -1`
  is the clean one that followed it. The whole eight-reset sequence above was
  sitting in `-b -2` the entire time, with journald now `storage: persistent`.

### Backups

Two stages, and the split is load-bearing: `restic` writes an encrypted
repository to the NVMe nightly, and `rclone` mirrors that repository to
Internxt whenever the uplink is usable. The local half needs no internet, so a
backup always happens; the offsite half is what survives the van.

Letting restic write straight to the cloud is the obvious simplification and it
does not work here. Internxt's rclone backend reports **no hashes and cannot
set modification times**, so rclone compares by size alone — which is wrong for
arbitrary files and exactly right for a restic repository, whose files are
immutable and content-addressed. restic *directly* onto Internxt fails even at
`init`, because the backend is slow to expose a file it just accepted and
restic reads back what it writes.

**Half the state here is SQLite, and copying an open SQLite file is not a
backup** — you get a torn file that restores as "database disk image is
malformed" months later. So every database in `backup_databases` is dumped
first (SQLite's online backup API, `pg_dumpall` for Immich and Jellystat) and
the live files are excluded in favour of the dumps.

That trade has one failure mode and it is silent: **a database excluded and
never dumped is in no snapshot while every run reports success.**
`frey-backup audit` walks the real filesystem for exactly that and alerts on
it. The same shape bit the dump naming itself — a dump that keeps its `.db`
extension matches the `*.db` exclude, so restic skips every dump and the
repository holds *no databases at all*, cheerfully. Dumps are named `.dump`,
and there is a test that fails if that changes.

Two external constraints worth knowing before debugging anything:
**rclone access to Internxt Drive is sold with the Ultimate plan only** (on a
lower tier it authenticates and then refuses, with nothing in the error naming
the subscription), and **Debian 13 ships rclone 1.60 while the `internxt`
backend arrived in 1.73** — so the role installs a pinned upstream `.deb`, and
the distribution package would fail with a generic config error instead.

`scripts/backup-check.sh` is the real test: it restores a database out of the
newest snapshot and runs SQLite's integrity check on it. Everything else only
proves the backup *ran*. See `docs/BACKUP.md` and `roles/backup/README.md`.

## Secrets

`inventory/group_vars/all/secrets.yml` is AES256 vault ciphertext and **is
tracked on purpose** — committing it is what lets a rebuild reproduce the FreyHub
passphrase and known networks. `.vault_pass` is gitignored and must stay
`chmod 600`.

Edit without ever decrypting on disk: `ansible-vault edit <file>`.

Enable the hooks once per checkout — `git config core.hooksPath git-hooks && chmod +x git-hooks/*`.
`pre-commit` encrypts rather than blocks: a staged plaintext vault file is
encrypted and re-staged, and if it also has unstaged edits only the *index* is
encrypted so those edits are not swept into the commit. It blocks on two things
it cannot safely fix — no `ansible-vault`/`.vault_pass`, and a plaintext
`vault_*:` value in an ordinary vars file (move it into the vault instead;
encrypting a general vars file would hide non-secret config from everyone).
A pure Jinja reference like `"{{ vault_x | default('') }}"` is fine.

## Things not to do

- Don't edit anything under `/opt/frey/` on the Pi by hand. Ansible generates it
  and will revert you — including compose files edited through Dockge, which the
  role mounts read-only for that reason. Lasting changes go in
  `roles/<module>/templates/`.
- Don't deploy services before the NVMe migration (`docs/NVME_MIGRATION.md`).
  Cloning a live root filesystem is safe on a fresh install, not once databases
  are running. `playbooks/nvme_migrate.yml` is destructive and not part of a
  normal deploy; on an already-migrated Pi it detects that and ends cleanly, so
  sweeping every playbook in `playbooks/` is safe. The same holds for
  `local_ai_retire.yml` and `rebind_container_limits.yml` — both are one-shot
  and idempotent. CI now syntax-checks `playbooks/*.yml` by glob, so a new one
  is covered without editing the workflow.
- Don't reference anything under `archive/legacy-stack/`. It is the previous
  stack, kept for reference, and is not on the role path.
- Don't pin a `:latest` image. Everything is version-pinned because an
  unattended pull on campground WiFi can hand you a broken container with no
  internet left to fix it. `identity_versions.authelia` especially: Authelia's
  config schema moves between minor releases, which is why the role runs
  `authelia validate-config` before restarting anything.

## Docs map

`docs/GATEWAY.md` radios, captive portals, deadman rollback, two-phase migration ·
`docs/IDENTITY.md` SSO, the `hub` label, certificates ·
`docs/MEDIA.md` · `docs/MONITORING.md` · `docs/SSH_ACCESS.md` the lockouts and the
whitelist · `roles/security_baseline/README.md` · `docs/NVME_MIGRATION.md` ·
`docs/BACKUP.md` the restore recipes, the Internxt plan constraint, and why
`.vault_pass` is the real single point of failure ·
`docs/ADDING_MODULES.md` Traefik label patterns and module contract ·
`README.md` architecture · `docs/IMPROVEMENTS.md` roadmap ·
`docs/LOCAL_AI_EVALUATION.md` the case for generalising and renaming
`campaign_ai`, and the model/runtime verdicts behind it ·
`docs/LOCAL_AI_AGENT_PLAN.md` the self-healing agent, its broker, and the
six mechanisms that hard-limit it ·
plus a `README.md` in every role.
