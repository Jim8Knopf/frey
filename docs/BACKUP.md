# Backup and Restore

Frey keeps an encrypted `restic` repository on the NVMe and mirrors it to
Internxt whenever the van has a usable uplink. The module is
[`roles/backup`](../roles/backup/README.md); this page is the half you need
when something has already gone wrong.

## Setting it up

Three secrets, one command:

```bash
ansible-vault edit inventory/group_vars/all/secrets.yml
```

```yaml
# The only key to the offsite repository. Generate it, do not invent it:
#   openssl rand -base64 32
vault_restic_password: "..."

vault_internxt_email: "you@example.com"
vault_internxt_password: "..."
```

Then deploy, log in once, and check:

```bash
ansible-playbook playbooks/site.yml --tags backup
ssh ansible@10.20.0.1                      # an interactive session
sudo frey-backup-offsite login             # type the 2FA code if asked
scripts/backup-check.sh
```

### The login is one interactive step, and it cannot be skipped

An email and a password are not enough for the `internxt` backend. It refuses
to start without a stored account **mnemonic** and OAuth token:

```
mnemonic is required - please run: rclone config reconnect internxt:
```

Neither can be derived from the password — both come back from a real login,
which is also the only place a two-factor code can be demanded. So the role
writes a *scaffold* (type, email, obscured password) and
`frey-backup-offsite login` completes it.

**Two-factor authentication is therefore fine, and costs one code, once.** The
login stores the mnemonic and a token, clears the code, and the token then
refreshes itself against `gateway.internxt.com`. The timer runs unattended
from then on. `frey-backup-offsite status` prints `login: done` once it has
happened, and nothing pushes before that — the gate reports `credentials`
rather than retrying every half hour against a remote that cannot work.

If re-authorising ever becomes a recurring chore, the **Internxt CLI** is the
way out: its `internxt login` takes `-t/--twofactortoken` (env `INXT_OTPTOKEN`),
which is the TOTP *secret* rather than a code, so it can re-authenticate with
no human present. It serves WebDAV, so that means
`backup_remote.type: webdav` — at the cost of Node ≥ 22.13 and a daemon on the
Pi, plus WebDAV's own gaps. Worth knowing about; not worth starting with.

Note that `internxt/rclone` on GitHub is the fork the backend was *developed*
in and is now behind upstream (no `2fa_code`, no `bucket`). The role pins
upstream 1.76.0 deliberately.

The first local backup reads about 110 GB and takes hours; the timer picks it
up at 03:30. The first offsite push is the same 110 GB over campground Wi-Fi
and is measured in days — it resumes from wherever it got to, so driving away
mid-transfer costs only the file in flight.

### Internxt sells rclone access with the Ultimate plan only

This is the one external constraint that can stop the offsite half dead.
Internxt's help centre states it for both documented routes — the native rclone
backend and the older WebDAV bridge — and steers everyone else to "a lifetime
Ultimate plan, which provides 5TB".

**On a lower tier the credentials authenticate and the transfer then refuses,
and nothing in the error mentions your subscription.** If
`frey-backup-offsite status` reports a usable uplink and the push still fails,
check the plan before anything else.

`backup_remote.type` covers the alternatives, and all three work because the
mirror only ever copies immutable files:

| Type | Route | Notes |
| --- | --- | --- |
| `internxt` | native rclone backend | needs Ultimate, and rclone 1.73+ |
| `webdav` | the Internxt CLI's local WebDAV bridge | slower; its missing `MKCOL`/`COPY` break most backup tools, but a plain copy survives |
| `s3` | Internxt Object Storage | a separate paid subscription, not part of a Drive plan; technically the best of the three |

## The thing that will actually lose your backup

`.vault_pass` is gitignored, so it exists only on the laptop.

The repository password lives in the committed vault, which is what lets a
rebuilt Pi reproduce it. But the vault is encrypted with `.vault_pass` — so
that one file is the root of the whole chain:

```
.vault_pass  →  secrets.yml  →  vault_restic_password  →  the backup
```

Lose it and the offsite copy is an undecryptable pile of blobs. **Keep
`.vault_pass` in a password manager, not only on the laptop.** No amount of
backup design compensates for losing it, and it is the single point of failure
that no alert here can watch.

## What is in a snapshot

```bash
sudo frey-backup status            # sets, sizes, recent snapshots
sudo restic -r /opt/frey/backup/repo snapshots --tag system
```

Two sets: `system` (configuration, the user directory, the CA, notes, the
database dumps) and `photos` (the Immich library). Media, torrents and Docker
are excluded on purpose — see the role README.

Databases are **not** in the snapshot as their live files. They are in it as
dumps under `/opt/frey/backup/staging/`, named `sqlite-<service>-<name>.dump`
and `postgres-<container>.sql`. The live files are excluded, because copying an
open SQLite database produces a torn file that restores as corruption.

## Restoring

### One file or directory

```bash
sudo restic -r /opt/frey/backup/repo restore latest \
  --tag system --include /opt/frey/appdata/sonarr/config.xml \
  --target /tmp/restore
```

restic stores absolute paths, so the file lands at
`/tmp/restore/opt/frey/appdata/sonarr/config.xml`. Restore somewhere harmless
first and copy into place yourself; never restore straight over a running
service's data directory.

The repository password comes from `/etc/frey/backup.env`, so run restic
through the wrapper or source that file first:

```bash
sudo sh -c '. /etc/frey/backup.env && restic -r /opt/frey/backup/repo snapshots'
```

### A SQLite database

The dump is a complete, consistent database file. Restoring it is a copy — with
one trap that will cost you the database if you miss it:

```bash
# 1. Stop the service. A running one holds the file open and will write over you.
sudo docker stop sonarr

# 2. Restore the dump.
sudo sh -c '. /etc/frey/backup.env && restic -r /opt/frey/backup/repo \
  restore latest --tag system \
  --include /opt/frey/backup/staging/sqlite-sonarr-sonarr.dump \
  --target /tmp/restore'

# 3. THE TRAP: remove the stale write-ahead log and shared-memory files.
#    They belong to the database you are replacing. Left in place, SQLite
#    replays them over the restored file and corrupts it - and the damage
#    looks like a bad backup rather than a bad restore.
sudo rm -f /opt/frey/appdata/sonarr/sonarr.db-wal \
           /opt/frey/appdata/sonarr/sonarr.db-shm

# 4. Put it in place, matching the ownership the container expects. Read the
#    uid from `docker top`, not `docker exec id` - the latter reports the
#    shell's user, not the application's.
sudo cp /tmp/restore/opt/frey/backup/staging/sqlite-sonarr-sonarr.dump \
        /opt/frey/appdata/sonarr/sonarr.db
sudo chown --reference=/opt/frey/appdata/sonarr/config.xml \
        /opt/frey/appdata/sonarr/sonarr.db

# 5. Start it, then check the service's own log rather than just the container.
sudo docker start sonarr
```

### A Postgres database (Immich, Jellystat)

The dump is `pg_dumpall` output with `--clean --if-exists`, so it drops and
recreates what it restores. Immich needs the cluster-level dump because its
vector extensions have to be recreated.

```bash
sudo docker stop immich_server immich_machine_learning

# Copy the dump INTO the container and restore from a file. Do not try to pipe
# SQL through `docker exec ... psql -c` - a quoted SQL literal does not survive
# ssh -> sh -c -> psql, and the failure surfaces as a nonsense error from the
# caller rather than as a quoting problem.
sudo docker cp /tmp/restore/opt/frey/backup/staging/postgres-immich_postgres.sql \
        immich_postgres:/tmp/restore.sql
sudo docker exec immich_postgres \
        psql --username=immich --dbname=postgres --file=/tmp/restore.sql
sudo docker exec immich_postgres rm -f /tmp/restore.sql

sudo docker start immich_server immich_machine_learning
```

### Everything, onto a new Pi

The order matters, because the restore needs a working Frey before it can read
the backup that rebuilds Frey.

1. **Build the Pi and migrate to NVMe first.** `docs/NVME_MIGRATION.md`. Never
   restore data onto the SD card and then clone a live filesystem.
2. **Deploy the stack empty**, so the directory layout, users and ownership all
   exist: `ansible-playbook playbooks/site.yml`. It will come up with no
   content, which is correct.
3. **Pull the repository back from Internxt.** The local repository is gone
   with the old drive, so fetch it before anything else:
   ```bash
   sudo frey-backup-offsite login           # interactive; 2FA code if asked
   sudo rclone --config /etc/frey/rclone.conf \
        copy internxt:frey/restic /opt/frey/backup/repo --progress
   ```
   This is the one step that needs real bandwidth. 110 GB on a campground link
   is days; do it somewhere with proper internet.
4. **Restore the `system` set**, then the databases service by service using
   the recipes above. Restore `photos` last: Immich will re-index from the
   files, and it is the slowest part by far.
5. **Re-run the deploy.** It reconciles anything the restore left inconsistent,
   and it is idempotent — the second run should report `0 changed`.

## Checking that it still works

```bash
scripts/backup-check.sh
```

Worth running monthly, and after anything that adds a service. It asserts the
timers are live, the repository opens, every set has a recent snapshot, no
database is excluded without a dump — and then **restores a database out of
the newest snapshot and runs SQLite's integrity check on it**. That last one is
the only check here that tests the backup rather than the backup job.

Alerts cover the same ground continuously: `FreyBackupMissing`,
`FreyBackupDumpFailing`, `FreyBackupUndumpedDatabase`,
`FreyBackupRepositoryUnhealthy`, `FreyBackupOffsiteStale` and
`FreyBackupOffsiteQuotaLow`. See
`roles/monitoring/templates/rules/backup.rules.yml.j2`.

### Reading the gate

`frey-backup-offsite status` prints a one-word verdict:

| Verdict | Means |
| --- | --- |
| `ok` | pushing |
| `none`, `limited`, `unknown` | no usable uplink — normal off-grid, not a fault |
| `portal` | a captive portal. It accepts the connection and answers everything with a sign-in page, which to rclone looks like a server returning nonsense. Treated as offline on purpose |
| `metered` | holding back deliberately; `backup_remote.skip_when_metered` |

A `warn` on the gate is not a failure. A van parked for a week with no internet
is supposed to look like this, and the local backup is still running nightly.

## Things not to do

- **Do not run `restic prune` after a failed integrity check.** Prune rewrites
  pack files and can turn a recoverable repository into an unrecoverable one.
  Run `restic check --read-data` first to find the extent.
- **Do not point the mirror at a repository you have just emptied.** It
  deletes remote files that are absent locally, which is how it stops growing
  — and how a local accident becomes a remote one. `backup_remote.max_delete`
  caps a single run and the script refuses a repository with no snapshots, but
  neither saves you from doing it twice.
- **Do not assume the offsite copy is independent.** It is a mirror, not a
  second backup: repository damage propagates to it on the next push. The
  protection against that is snapshot retention, not the second location.
- **Do not add `/opt/frey/data` to a backup set.** It reads like a tidy-up and
  would try to upload 390 GB of re-acquirable media. There is a test that
  fails if anyone does.
