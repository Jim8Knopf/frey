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

```bash
sudo frey-wifi join "Campground WiFi"      # prompts for the password
sudo frey-wifi join "Cafe Free WiFi" --open
sudo frey-wifi list                        # everything this Pi knows
sudo frey-wifi forget "Campground WiFi"
sudo frey-wifi export                      # vault snippet, passwords withheld
```

`join` connects now **and** remembers, so the next visit needs nothing. There
are three kinds of uplink network and the difference matters:

| Kind | Prefix | Autoconnect | Survives a rebuild |
| --- | --- | --- | --- |
| declared | `frey-uplink-*` | yes, by priority | yes — it is in the vault |
| saved | `frey-saved-*` | yes, by priority | **no** — this Pi only |
| open | `frey-open-*` | never, by design | no |

Saved networks use a third prefix because the other two each destroy such a
network *silently*: a profile under `connection_prefix` is deleted by the
prune step unless it is in `networks`, so the next deploy erases it, and one
under `autojoin_open.profile_prefix` has its autoconnect disabled on every
autojoin run, so it never comes up by itself again. Either way the network is
just gone next time, with nothing logged.

Saved is therefore a staging area, not a destination. `frey-wifi export`
prints the `vault_uplink_networks` snippet for everything saved; paste it in
with `ansible-vault edit inventory/group_vars/all/secrets.yml`, deploy, then
`frey-wifi forget` each one — a network must not be both declared and saved,
or there are two profiles for it and the prune step owns only one.

`join` refuses FreyHub's own SSID, and refuses a network the vault already
declares (pointing at `ansible-vault edit` instead, since a change here is
reverted by the next deploy without a word). It also deletes the
opportunistic `frey-open-*` profile for the same SSID and clears the
selector's failure backoff, so a network joined on purpose is not then
skipped for hours. A join that does not come up keeps the profile: a wrong
password or an AP out of range still leaves something to retry.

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
