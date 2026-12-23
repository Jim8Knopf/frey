# network_gateway

Runs the FreyHub access point, DHCP/DNS and NAT, and connects an optional Wi-Fi
uplink. The AP works offline. Settings are in `inventory/group_vars/all/network.yml`;
the AP password and known-network credentials come from the vault.

The built-in `wlan0` defaults to the AP and USB `wlan1` to the uplink; the
interfaces must differ. Open-network autojoin and the USB watchdog operate on
the uplink only. Captive-portal auto-accept is restricted to opted-in SSIDs.
See [GATEWAY](../../docs/GATEWAY.md) for configuration, portal behavior,
recovery, migration and verification.

Tags: `uplink` configures uplink profiles, `portal` the portal helper, `hub`
the AP/DHCP/DNS/NAT, and `network` or `gateway` the full role.

The role identifies the SSH control interface from `SSH_CLIENT` and refuses
to convert it to an AP. AP changes arm a rollback timer until the run commits.
Only override `network_gateway.safety.allow_reconfigure_control_interface`
when a known-good recovery path exists.

## Joining a network on site

Use the ordinary NetworkManager tools. There is no Frey-specific command for
this on purpose:

```bash
sudo nmcli device wifi connect "Campground WiFi" password "secret" ifname wlan1
sudo nmcli device wifi connect "Cafe Free WiFi" ifname wlan1   # open network
sudo nmcli connection show                                      # what is remembered
sudo nmcli connection delete "Campground WiFi"                  # forget it
```

`nmcli device wifi connect` creates a profile with **autoconnect already on**,
so it is a complete join-and-remember by itself, and the profile name matches
none of the role's prefixes — which is what keeps it safe. The prune step
deletes only `connection_prefix`-* profiles absent from `networks`, and
autojoin disables autoconnect only on `autojoin_open.profile_prefix`-* ones.
A profile named for its SSID is touched by neither.

Two things make that work rather than merely appear to:

- `/etc/NetworkManager/conf.d/90-frey-uplink.conf` sets `wifi.powersave` and
  `ipv4.route-metric` as **connection defaults matched on the uplink
  interface**, so every profile on that radio inherits the settings this
  adapter needs no matter which tool created it. Powersave matters most:
  deep power save is the usual reason an rtw88 USB adapter stops answering
  while still on the bus, and the AP radio cannot scan, so losing the uplink
  adapter leaves the van unable to look for any network at all. Verify it on
  a live association with `iw dev wlan1 get power_save` — **not** with
  `nmcli connection show`, which keeps printing the profile's stored
  `default`/`-1` because NetworkManager applies connection defaults at
  activation without writing them into the profile.
- autojoin decides which profiles are its business by **autoconnect, not by
  name**. Were it matching prefixes, a profile made this way would be
  invisible to it: the selector would build a second, opportunistic profile
  for an SSID that already had a working one, and a dead one would never be
  abandoned.

`ipv6.method` cannot be set as a connection default — NetworkManager accepts
defaults only for properties whose unset state means "consult the
configuration", and `ipv6.method` has a real default of `auto`. The role's own
profiles set `ignore`; a hand-made one keeps `auto`. That is a consistency
difference, not a fault: the AAAA trap behind `ignore` is handled a layer
down, by `frey-media-dns` filtering AAAA for the container stack.

To make a network survive a rebuild it has to be **declared**, which means the
vault — `nmcli` profiles live only on this Pi:

```bash
ansible-vault edit inventory/group_vars/all/secrets.yml   # add to vault_uplink_networks
```

Then delete the local profile, or there are two profiles for one network and
the prune step owns only one.

## When the stick is on the bus but blind

The uplink adapter has a failure mode where it keeps answering everything you
can ask it and sees nothing: present on the USB bus, netdev up, NetworkManager
at state 30, scans still *completing* on schedule — and every scan returning
zero networks. On 2026-12-24 that lasted **11h32m**, with autojoin logging
`no scan results on wlan1` 704 times, until the stick was physically
unplugged and replugged.

The watchdog's `scan_stall_seconds` cannot catch it, and the reason is worth
keeping: that check watches NetworkManager's `LastScan` clock precisely
because an empty scan list is normal when parked somewhere remote. Here the
clock kept advancing, so the radio looked healthy by every hardware test
there is.

What separates "wedged" from "wilderness" is that **this host broadcasts its
own AP on the other radio, a few centimetres away**. A working uplink radio
always sees that SSID — measured as the strongest of 18 networks, signal 64 —
no matter where the van is. So `hub_invisible_seconds` treats losing sight of
FreyHub itself as the fault, which needs no guess about how many networks a
real location ought to have and cannot false-alarm off-grid. It is skipped
when the AP is not running, because then there is no beacon to miss.

Two implementation details that bite:

- The scan list is read with `nmcli -g SSID device wifi list ifname <if>
  --rescan no`, and **`--rescan` must come after `list`**. In any earlier
  position nmcli rejects it as unknown and prints an error *on stdout* — which
  a line count reads as "one network is visible", i.e. the check would call a
  wedged radio healthy, which is the exact fault it exists to catch.
- A missing beacon buys one scan of its own before being believed. With
  autojoin disabled nothing else refreshes the cache, and resetting a good
  adapter because its scan list was merely stale is a worse bug than the one
  being fixed.

Recovery is the existing ladder — interface bounce, `usbreset`, driver
rebind, module reload — cheapest first, escalating on each repeat, bounded by
`cooldown_seconds` and `max_actions_per_hour`. Note that before this fix that
ladder had **never once run** on this host, so judge it by
`journalctl -t frey-uplink-usb-watchdog`, not by its presence.

## Why the uplink stops autoconnecting

Every long uplink outage so far has been the selector choosing badly and then
being unable to change its mind, not the radio failing. The radio can only do
one thing at a time: each association attempt takes it out of service for
roughly 26 seconds, during which it cannot scan and NetworkManager cannot
autoconnect a declared network. Three settings decide whether that time is
spent well, and all three were once set to values that guaranteed it was not.

- **`failure_backoff_seconds` must exceed `interval_seconds`.** Set equal, the
  skip marker expires exactly as the next timer run begins, so it suppresses
  nothing and a dead AP is re-attempted every single run. One dead vehicle AP
  (`MiWAY-b002472050bf`) absorbed 230 attempts over 15h15m that way. The role
  now asserts this at deploy time. The window also doubles per consecutive
  failure up to `failure_backoff_max_seconds`, because even a correct flat
  window still retries a permanently dead AP for as long as the van is parked
  beside it.
- **`unusable_grace_seconds: 0` disables abandonment entirely.** Nothing else
  in the system drops an uplink that associated and then carried no traffic,
  so the Pi sits on it until the van physically drives away — unplugging the
  adapter is the only recovery left, which is exactly the symptom it produced.
  The guard the 0 was reaching for is already built in: the script abandons
  only on an explicit `limited`/`none` verdict sustained unbroken across the
  whole window, and never abandons a captive portal or an `unknown` verdict.
- **`min_signal: 0` makes every open AP a candidate**, including a router's
  config SSID at signal 7. `nmcli` SIGNAL is 0-100; below ~35 an association
  tends to succeed and then carry nothing, which is worse than staying down
  because it looks connected.

`ssid_deny_patterns` exists because the strongest open signal in range is
often not a network at all but an appliance advertising its own onboarding AP
— a television, an air conditioner, a printer, a trailer brake controller.
Those win the selector outright. Patterns are globs matched case-insensitively
against the whole SSID; keep them device-class specific, because a pattern
that over-matches silently blocks a real uplink and nothing reports it.

When the uplink is down, read `journalctl -t frey-uplink-autojoin` first: it
names the network it chose, the failure count and the window it is waiting
out. A silent log means no candidate passed the filters, which parked in the
wilderness is the normal and correct outcome.
