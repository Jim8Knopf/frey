# backup

Encrypted backups of everything in the van that cannot be downloaded again,
kept on the NVMe and mirrored to Internxt when there is an uplink.

## Why it is two stages

| Stage | What | Needs internet |
| --- | --- | --- |
| local | `restic` writes an encrypted repository to `/opt/frey/backup/repo` | no |
| offsite | `rclone` mirrors that repository to Internxt | yes, and waits |

Collapsing the two and letting restic write straight to the cloud looks
simpler and is wrong here, for three reasons that are all specific to this van:

1. **The van usually has no uplink.** A backup that only runs with internet is
   not a backup. The local stage never needs one.
2. **Internxt's rclone backend reports no hashes and cannot set modification
   times**, so rclone has nothing to compare but size. For arbitrary files that
   is how you silently keep a stale copy; for a restic repository it is exactly
   right, because every file in one is immutable and named after a hash of its
   own contents. A path never changes content, so a size comparison cannot miss
   a change.
3. **restic straight onto Internxt is reported broken.** The backend is slow to
   expose a file it has just accepted and restic reads back what it writes, so
   even `restic init` fails with "object not found"
   ([internxt/cli#133](https://github.com/internxt/cli/issues/133)). The mirror
   only ever copies, and retries.

## What is backed up

Two sets, one restic tag each, independently switchable in
`inventory/group_vars/all/backup.yml`.

| Set | Holds | Size (2026-12-04) |
| --- | --- | --- |
| `system` | service configuration, the user directory, Authelia's second-factor secrets, generated API keys, the CA, notes, and the database dumps | a few GB |
| `photos` | `/opt/frey/data/photos`, the Immich library | 103 GB |

Deliberately **not** backed up: `data/media` (390 GB, re-acquirable),
`data/torrents`, `/opt/frey/docker` (rebuilt from pinned images), the language
model weights, and the Prometheus and Loki stores.

The sets name whole trees on purpose, so a service added next month is included
without anyone remembering to add it. `backup_excludes` keeps the junk out by
kind rather than by service.

## The dump stage, and the one way this can lose data

Half the state here is SQLite, open and in write-ahead-log mode while the
backup runs. **Copying such a file is not a backup**: you get a torn file, or
one missing everything still in its WAL, and it restores as "database disk
image is malformed" months later.

So every database in `backup_databases` is dumped first — SQLite through its
own online backup API, Postgres through `pg_dumpall` — and the live files are
then excluded in favour of the dumps.

That trade has exactly one failure mode: **a database excluded and never
dumped is in no snapshot at all, while every run reports success.** Three
things guard it:

- `frey-backup audit` walks the real filesystem and reports any database that
  is excluded and uncovered. It runs as part of every backup and raises
  `FreyBackupUndumpedDatabase`.
- `roles/backup/tests/test_backup_config.py` catches the same mistake offline,
  in CI, along with the inverse (a database dumped but not excluded, so both
  the dump and the torn original end up in the snapshot).
- The dumps are named `*.dump`, never `*.db`. A dump that kept its source
  extension would match the very exclude patterns that remove the originals,
  so restic would skip every dump and the repository would hold **no
  databases** while reporting complete success. This one is tested explicitly.

## Required variables

Three vault keys. None is generated, deliberately:

```yaml
vault_restic_password: "..."      # REQUIRED. openssl rand -base64 32
vault_internxt_email: "..."       # the Internxt account
vault_internxt_password: "..."
```

`vault_restic_password` is the only secret in this stack that cannot be
regenerated — it is the one key to the offsite repository. Every other
generated secret lives on the Pi, which is precisely what makes that pattern
wrong here: a key stored only on the drive the backup exists to survive is no
key at all. It comes from the committed vault so that it outlives the Pi.

The role refuses to deploy without it rather than generating one.

## Commands

```bash
ansible-playbook playbooks/site.yml --tags backup

sudo frey-backup run            # the whole nightly sequence
sudo frey-backup dump           # just the database dumps
sudo frey-backup audit          # databases excluded but not dumped
sudo frey-backup verify         # restic check
sudo frey-backup restore-test   # restore a database and prove it opens
sudo frey-backup status         # what is in the repository

sudo frey-backup-offsite login  # ONE-TIME, interactive: 2FA code goes here
sudo frey-backup-offsite push   # mirror now, if the uplink allows
sudo frey-backup-offsite status # login state, gate verdict, remote quota
sudo frey-backup-offsite check  # what differs, changing nothing
```

**Nothing pushes until `login` has been run once.** The `internxt` backend
refuses to start without a stored account mnemonic and token, and neither can
be derived from the password — they come back from a real login, which is also
the only place a two-factor code can be demanded. After that one code the
token refreshes itself and the timer is unattended. `status` prints
`login: done`.

## Validation

```bash
scripts/backup-check.sh                    # the real check, from the laptop
scripts/backup-check.sh --no-restore-test  # faster
scripts/backup-check.sh --push             # also try an offsite push now
```

`backup-check.sh` does not check that the backup ran. It restores a database
out of the newest snapshot and runs SQLite's integrity check on it, which is
the only assertion that tests the backup rather than the backup job.

## Traps

- **rclone must come from upstream, not Debian.** Debian 13 ships 1.60 and the
  `internxt` backend arrived in 1.73. On 1.60 the remote type simply does not
  exist, and the error is a generic config complaint that never mentions a
  version. The role installs a pinned, checksummed 1.76.0 `.deb`.
- **rclone access to Internxt Drive is sold with the Ultimate plan only.** On a
  lower tier it authenticates and then refuses, and nothing in the error
  mentions the subscription. `backup_remote.type` can be switched to `webdav`
  or `s3` for the other access routes.
- **`${#array[@]}` cannot be written in these templates.** `${#` opens a Jinja
  comment, so the template fails to render — or worse, swallows everything up
  to the next `#}`. Emptiness is tested with `[ -n "${arr[*]:-}" ]` instead.
- **The Postgres dumps are written to a file inside the container and copied
  out, never piped.** `docker exec ... > file` truncates at around four
  kilobytes often enough to matter on this Pi, and a truncated SQL dump is
  still a plausible text file that restores most of a schema and then stops.
- **The mirror deletes.** That is how the offsite copy stops growing as prune
  reclaims space, and it is also how a local accident becomes a remote one.
  `backup_remote.max_delete` caps one run, and the script refuses to mirror a
  repository with no snapshots.

See [docs/BACKUP.md](../../docs/BACKUP.md) for the restore procedure.
