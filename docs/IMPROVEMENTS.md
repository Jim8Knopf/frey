# Improvement ideas

- Add backups, including consistent dumps of *arr databases and Jellyfin metadata.
- Automate Jellyfin SSO configuration and Audiobookshelf OIDC when their
  configuration interfaces support reliable automation. Seed Seerr's first run
  once its settings schema is pinned.
- Require HTTPS everywhere when all clients trust the Frey CA; consider
  two-factor authentication for acquisition services.
- Consider a base system module, service scaffolding, per-module check-mode
  tests, and a preflight check for missing radios.
- Consider an Ethernet uplink, a captive-portal URL helper, and a gateway
  verification script.
- **Audiobooks have no working source, and the fix is parked.** Measured
  2026-12-22: the VPN exit blackholes `176.97.124.219` — no TCP on 80 or 443
  from inside the tunnel, on two independent Riseup endpoints, while the Pi
  fetched the site in 0.82 s one hop outside — and that host serves *both*
  AudioBookBay and EBookBay (`ebb.la` resolves to the same address). It was 72
  of ReadMeABook's 76 lifetime grabs. Every remaining public indexer is
  reachable and carries the wrong catalogue: `Wandering Inn` in category 3030
  returned nothing across all of them, while a generic `audiobook` query
  returned 161 results. The answer is **MyAnonamouse**, reachable through the
  tunnel and — unlike 1337x and AudioBookBay — not behind Cloudflare, so it
  needs no Byparr solve (now 45–130 s against ReadMeABook's 60 s budget). It is
  commented out in `media_indexers` because a private tracker is a standing
  commitment; uncomment it and add `vault_media_api_keys.myanonamouse_id` to
  turn it on. See `roles/media_acquisition/README.md`.
- **ReadMeABook is pinned at 1.2.13 and the bump is real work.** 1.4.0 fixes
  the two faults that matter (a 180 s Prowlarr search timeout instead of 60 s,
  and a nightly retry that starts 2 searches a minute instead of up to 50 at
  once — measured, 111 at once, all timing out). But all five bilingual patch
  anchors are gone, and `patchWorks` is still needed: 1.4.0's dedup predicate
  never looks at language, so German and English editions still collapse
  together. Its code is inlined into 37 chunks in 8 identifier spellings, so
  covering it means 37 anchors and 37 digests or a regex that gives up the
  fail-closed guarantee. Note that 1.4.0's "volumes no longer merged" release
  note is about works *merging* and does **not** fix the volume bug — that line
  is unchanged but for a rename. See `inventory/group_vars/all/images.yml`.
- **AudioBookRequest is the source of the random books.** It auto-downloads on
  a fuzzy title match with the author not decisive (`quality_auto_download=1`,
  `quality_title_exists_ratio=90`), and marks the request satisfied, so the
  wrong book is never retried: all four of its requests grabbed a different
  book by a different author. It duplicates ReadMeABook, which matches on
  author + series + volume. Turning it off is `media_enable.audiobookrequest:
  false` — remembering that de-registering stops a module deploying, not
  running.
- Add an MQTT broker when external sensors need one. Consider remote access
  through Tailscale if remote dashboards or a second access path become useful.
- Continue the [campaign assistant plan](CAMPAIGN_ASSISTANT_PLAN.md).
- The read-only observer was retired on 2026-11-19
  ([LOCAL_AI_RIGHTSIZING.md](LOCAL_AI_RIGHTSIZING.md)): it was the only caller
  of the model, wrote 302 reports nobody read, and evicted the prompt cache so
  every human turn was a cold one. Its designed replacement — a gated
  escalation hung off the relay, which Alertmanager already webhooks, asking
  the model once and only when `frey-self-heal` has no recipe or its repair did
  not hold — is deliberately **unbuilt**:
  [LOCAL_AI_AGENT_PLAN.md §7a](LOCAL_AI_AGENT_PLAN.md). It re-creates an
  autonomous consumer of the single model slot, so build it when something
  concrete asks for it rather than on principle.
