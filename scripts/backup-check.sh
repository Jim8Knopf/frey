#!/usr/bin/env bash
# =============================================================================
# backup-check.sh - assert the backup could actually be restored
# =============================================================================
#
# A backup is the one subsystem whose failure is invisible by construction.
# Nothing stops working, nothing goes unhealthy, no page returns an error. You
# find out at the restore, which is the worst possible moment to find out.
#
# So this does not check that the backup job ran. It checks the things that
# decide whether the backup is worth having:
#
#   1. The tools are installed, and rclone is new enough to have the Internxt
#      backend at all. Debian ships 1.60; the backend arrived in 1.73.
#   2. Both timers are enabled and the last run did not fail.
#   3. The repository opens with the password the Pi actually holds, and has a
#      recent snapshot for every enabled set.
#   4. No database is excluded from the file backup without a dump covering
#      it. That combination is data missing from every snapshot, while every
#      run reports success.
#   5. A REAL RESTORE: one database dump is restored out of the newest
#      snapshot and checked with SQLite's own integrity check. This is the only
#      assertion here that tests the backup rather than the backup job.
#   6. The offsite mirror - when it last completed, why it is waiting if it is,
#      and how much of the storage plan is left.
#
#   scripts/backup-check.sh                    # check
#   scripts/backup-check.sh --no-restore-test  # skip the restore (faster)
#   scripts/backup-check.sh --push             # also try an offsite push now
#
# Everything runs over one multiplexed SSH connection, for the reason
# monitoring-check.sh spells out: a burst of separate connections can trip
# OpenSSH's PerSourcePenalties and lock this address out of port 22.
#
# Exits non-zero if any assertion fails.
#
set -uo pipefail

PI_ADDR="${PI_ADDR:-10.20.0.1}"
PI_USER="${PI_USER:-ansible}"
PI_KEY="${PI_KEY:-$HOME/.ssh/id_rsa_ansible}"
TEXTFILE_DIR="${TEXTFILE_DIR:-/opt/frey/metrics/textfile}"
REPO_DIR="${REPO_DIR:-/opt/frey/backup/repo}"
MIN_RCLONE="1.73"
# Two nights: one failed run is bad luck, two is a fault.
STALE_HOURS="${STALE_HOURS:-36}"

DO_RESTORE_TEST=1
DO_PUSH=0
for arg in "$@"; do
  case "$arg" in
    --no-restore-test) DO_RESTORE_TEST=0 ;;
    --push) DO_PUSH=1 ;;
    -h | --help) sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 64 ;;
  esac
done

fails=0
pass() { printf '  \033[32mok\033[0m    %-44s %s\n' "$1" "${2:-}"; }
warn() { printf '  \033[33mwarn\033[0m  %-44s %s\n' "$1" "${2:-}"; }
fail() { printf '  \033[31mFAIL\033[0m  %-44s %s\n' "$1" "${2:-}"; fails=$((fails + 1)); }
head2() { printf '\n\033[1m%s\033[0m\n' "$1"; }

SSH_CTL="$(mktemp -u "${TMPDIR:-/tmp}/frey-backup-ssh-XXXXXX")"

ssh_pi() {
  ssh -n -o BatchMode=yes -o StrictHostKeyChecking=no \
      -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 \
      -o ControlMaster=auto -o ControlPath="${SSH_CTL}" -o ControlPersist=60 \
      -i "${PI_KEY}" "${PI_USER}@${PI_ADDR}" "$@" 2>/dev/null
}

cleanup_ssh() {
  if [ -S "${SSH_CTL}" ]; then
    ssh -O exit -o ControlPath="${SSH_CTL}" "${PI_USER}@${PI_ADDR}" >/dev/null 2>&1
  fi
  return 0
}
trap cleanup_ssh EXIT

if ! ssh_pi true; then
  echo "cannot reach ${PI_USER}@${PI_ADDR} - join FreyHub, or set PI_ADDR" >&2
  exit 1
fi

echo "Frey backup check - ${PI_USER}@${PI_ADDR}"

# ------------------------------------------------------------------------------
head2 "Tooling"
# ------------------------------------------------------------------------------
restic_version="$(ssh_pi "restic version 2>/dev/null | head -n1")"
if [ -n "${restic_version}" ]; then
  pass "restic installed" "${restic_version}"
else
  fail "restic installed" "absent - the local backup cannot run"
fi

rclone_version="$(ssh_pi "rclone version 2>/dev/null | head -n1 | awk '{print \$2}' | tr -d v")"
if [ -z "${rclone_version}" ]; then
  fail "rclone installed" "absent - no offsite push is possible"
elif [ "$(printf '%s\n%s\n' "${MIN_RCLONE}" "${rclone_version}" | sort -V | head -n1)" != "${MIN_RCLONE}" ]; then
  # Debian's 1.60 installs and runs perfectly and simply has no `internxt`
  # remote type, so the failure looks like a bad config rather than an old
  # binary. Worth naming explicitly.
  fail "rclone new enough" "${rclone_version} < ${MIN_RCLONE} - no internxt backend"
else
  pass "rclone new enough" "${rclone_version}"
fi

if ssh_pi "command -v sqlite3 >/dev/null"; then
  pass "sqlite3 installed"
else
  fail "sqlite3 installed" "absent - no SQLite database can be dumped consistently"
fi

# ------------------------------------------------------------------------------
head2 "Timers"
# ------------------------------------------------------------------------------
for unit in frey-backup frey-backup-offsite; do
  state="$(ssh_pi "systemctl is-enabled ${unit}.timer 2>/dev/null")"
  if [ "${state}" = "enabled" ]; then
    next="$(ssh_pi "systemctl show -p NextElapseUSecRealtime --value ${unit}.timer 2>/dev/null")"
    pass "${unit}.timer enabled" "next ${next:-unknown}"
  else
    fail "${unit}.timer enabled" "${state:-missing}"
  fi

  # Result alone is a LIE on a unit that has never run: systemd reports
  # `success` by default, so a backup that has never once executed read as
  # healthy here. Ask when it last started instead - that is empty only if it
  # really has not run - and read Result only to judge a run that happened.
  started="$(ssh_pi "systemctl show -p ExecMainStartTimestamp --value ${unit}.service 2>/dev/null")"
  result="$(ssh_pi "systemctl show -p Result --value ${unit}.service 2>/dev/null")"
  if [ -z "${started}" ]; then
    fail "${unit} has run" "never - the timer is enabled but nothing has executed"
  else
    case "${result}" in
      success) pass "${unit} last run" "success (${started})" ;;
      *) fail "${unit} last run" "${result}" ;;
    esac
  fi
done

# ------------------------------------------------------------------------------
head2 "Repository"
#
# Parsed on the Pi, not here: moving JSON over a multiplexed connection
# truncates unpredictably, and a truncated snapshot list parses as "no
# snapshots", which would report a healthy backup as missing.
# ------------------------------------------------------------------------------
if ssh_pi "sudo test -s ${REPO_DIR}/config"; then
  pass "repository exists" "${REPO_DIR}"
else
  fail "repository exists" "nothing at ${REPO_DIR} - has a deploy run?"
fi

# `frey-backup status` prints its header whether or not restic can open
# anything, so its output is no evidence at all - it reported "repository
# opens: ok" beside "repository exists: FAIL". Ask restic directly instead.
# This is the check that catches a repository written under a password the
# scripts cannot reproduce, which fails with "wrong password or no key found"
# and is otherwise indistinguishable from an empty one.
if ssh_pi "sudo /usr/local/bin/frey-backup verify >/dev/null 2>&1"; then
  pass "repository opens and passes its integrity check"
else
  opens="$(ssh_pi "sudo sh -c '. /etc/frey/backup.env; export RESTIC_PASSWORD; restic -r ${REPO_DIR} cat config >/dev/null 2>&1 && echo yes'")"
  if [ "${opens}" = "yes" ]; then
    fail "repository integrity check" "opens, but restic check failed"
  else
    fail "repository opens" "restic cannot read it - wrong password, or not initialised"
  fi
fi

# Snapshot age per set, from the metrics the backup itself publishes - which
# are absolute timestamps, so they stay honest even if the writer has died.
ages="$(ssh_pi "awk '/^frey_backup_last_snapshot_timestamp_seconds\\{/ {print \$0}' ${TEXTFILE_DIR}/frey-backup.prom 2>/dev/null")"
if [ -z "${ages}" ]; then
  fail "snapshots present" "no per-set snapshot metric - the backup has not completed"
else
  now="$(ssh_pi "date +%s")"
  while IFS= read -r line; do
    [ -n "${line}" ] || continue
    set_name="$(printf '%s' "${line}" | sed -n 's/.*set="\([^"]*\)".*/\1/p')"
    stamp="$(printf '%s' "${line}" | awk '{print $NF}')"
    hours=$(( (now - stamp) / 3600 ))
    if [ "${hours}" -le "${STALE_HOURS}" ]; then
      pass "set '${set_name}' snapshot age" "${hours}h"
    else
      fail "set '${set_name}' snapshot age" "${hours}h - older than ${STALE_HOURS}h"
    fi
  done <<< "${ages}"
fi

for metric in frey_backup_dump_failures frey_backup_set_failures; do
  value="$(ssh_pi "awk '/^${metric} / {print \$2}' ${TEXTFILE_DIR}/frey-backup.prom 2>/dev/null")"
  if [ -z "${value}" ]; then
    warn "${metric}" "not reported yet"
  elif [ "${value}" = "0" ]; then
    pass "${metric}" "0"
  else
    fail "${metric}" "${value}"
  fi
done

# ------------------------------------------------------------------------------
head2 "The exclude/dump trade"
#
# The one way this design can lose data on its own: a live database excluded
# from the file backup with no dump standing in for it is in no snapshot, and
# nothing else reports it.
# ------------------------------------------------------------------------------
audit="$(ssh_pi "sudo /usr/local/bin/frey-backup audit 2>&1")"
audit_rc=$?
if [ "${audit_rc}" -eq 0 ]; then
  pass "every excluded database is dumped"
else
  fail "every excluded database is dumped" "$(printf '%s' "${audit}" | grep -c 'AUDIT:') undumped"
  printf '%s\n' "${audit}" | sed -n 's/^.*AUDIT: /        /p' | head -n 10
fi

# ------------------------------------------------------------------------------
head2 "Restore"
# ------------------------------------------------------------------------------
if [ "${DO_RESTORE_TEST}" -eq 1 ]; then
  restore="$(ssh_pi "sudo /usr/local/bin/frey-backup restore-test 2>&1")"
  case "${restore}" in
    *"restore-test: ok"*)
      pass "restored a database and it opened" "$(printf '%s' "${restore}" | sed -n 's/.*(\(.*\)).*/\1/p')"
      ;;
    *SKIPPED*)
      warn "restore test" "skipped - no dumped database is present on the Pi"
      ;;
    *)
      fail "restore test" "$(printf '%s' "${restore}" | tail -n1)"
      ;;
  esac
else
  warn "restore test" "skipped by --no-restore-test"
fi

# ------------------------------------------------------------------------------
head2 "Offsite"
# ------------------------------------------------------------------------------
if [ "${DO_PUSH}" -eq 1 ]; then
  echo "  (pushing now - this can take a long time on a weak uplink)"
  ssh_pi "sudo /usr/local/bin/frey-backup-offsite push" >/dev/null 2>&1
fi

offsite_status="$(ssh_pi "sudo /usr/local/bin/frey-backup-offsite status 2>&1")"
if [ -z "${offsite_status}" ]; then
  fail "offsite script runs" "no output"
else
  gate="$(printf '%s\n' "${offsite_status}" | sed -n 's/^gate: *//p' | tr -d ' ')"
  last="$(printf '%s\n' "${offsite_status}" | sed -n 's/^last success: *//p')"
  login="$(printf '%s\n' "${offsite_status}" | sed -n 's/^login: *//p')"

  # The `internxt` backend will not start without a stored mnemonic, which
  # only an interactive login produces. Checked before the gate, because an
  # unusable uplink is normal here and this is not - and because the symptom
  # is otherwise a generic transfer error that says nothing about the one
  # action that fixes it.
  case "${login}" in
    done) pass "logged in to the remote" ;;
    "") warn "logged in to the remote" "not reported - old script version?" ;;
    *) fail "logged in to the remote" "run: sudo frey-backup-offsite login" ;;
  esac
  case "${gate}" in
    ok) pass "uplink gate" "usable" ;;
    metered) warn "uplink gate" "metered - holding back on purpose" ;;
    none | portal | limited | unknown)
      # Not a failure. This is the normal state of a van parked somewhere
      # without working internet, and the backup is still being taken locally.
      warn "uplink gate" "${gate} - waiting for a usable uplink"
      ;;
    *) warn "uplink gate" "${gate:-unknown}" ;;
  esac

  if [ "${last}" = "never" ]; then
    fail "offsite mirror has completed" "never - every copy is still on the Pi"
  else
    pass "offsite mirror has completed" "${last}"
  fi

  quota="$(printf '%s\n' "${offsite_status}" | sed -n '/remote quota/,$p' | tail -n +2 | tr -s ' ' | head -n 4)"
  [ -n "${quota}" ] && printf '%s\n' "${quota}" | sed 's/^/        /'
fi

# ------------------------------------------------------------------------------
head2 "Metrics"
# ------------------------------------------------------------------------------
for file in frey-backup.prom frey-backup-offsite.prom; do
  age="$(ssh_pi "stat -c %Y ${TEXTFILE_DIR}/${file} 2>/dev/null")"
  if [ -z "${age}" ]; then
    warn "${file}" "absent - no backup alert can fire"
  else
    now="$(ssh_pi "date +%s")"
    pass "${file}" "written $(( (now - age) / 60 )) min ago"
  fi
done

printf '\n'
if [ "${fails}" -eq 0 ]; then
  printf '\033[32mAll backup assertions passed.\033[0m\n'
  exit 0
fi
printf '\033[31m%d assertion(s) failed.\033[0m\n' "${fails}"
exit 1
