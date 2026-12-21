#!/usr/bin/env bash
#
# Find out why a requested audiobook has not arrived.
#
# Run from the repository root, from a machine that can reach the Pi:
#
#     scripts/audiobook-check.sh
#
# A request crosses five services between "I want this book" and a file on
# disk - AudioBookRequest or ReadMeABook, Prowlarr, the Cloudflare solver,
# qBittorrent, then Chaptarr or the import helper. On 2026-12-08 four requests
# had been stuck since 27 October, and the reason nobody knew is that each
# fault was individually invisible: every container healthy, every probe
# green, and the only evidence a per-request error message inside one app's
# web UI. This checks the six things that were wrong that day, in the order
# that makes the next one readable:
#
#   1. The Cloudflare solver can start a browser. Byparr leaks a Firefox
#      process whenever a page crashes mid-solve, until its pid cgroup refuses
#      the next fork. Only 1337x is tagged for the solver, so the whole thing
#      reads as one flaky tracker - and 1337x is the biggest audiobook source
#      in this inventory.
#
#   2. No indexer ban is ESCALATING. A ban is the standing condition of a
#      public-tracker setup; a ban whose deadline keeps moving means something
#      is retrying into a fault, and each failed retry costs another 24 hours.
#
#   3. The shared media tree is writable by the media group. A bulk library
#      copy over SSH lands as root with no group write bit, and imports into
#      it then die with EACCES while every container stays healthy.
#
#   4. frey-audiobook-import is not failing.
#
#   5. ReadMeABook's database pool is not filling with leaked connections.
#
#   6. Chaptarr's authors are monitored, so its requests can be searched for
#      at all.
#
# ERRORS ARE REPORTED WITH THEIR AGE, AND THAT IS THE POINT
#
# Section 5 prints the newest occurrence of each error class, not just a
# count. Two of the four errors on screen on 2026-12-08 were six days old and
# one was two days old; reading them as current sent the investigation to the
# wrong service twice, and the same mistake had already been made once with
# Grafana. A count tells you what broke. Only a timestamp tells you what is
# breaking.
#
# Exits non-zero if any assertion fails, so it is usable from a cron job.

set -uo pipefail

PI_ADDR="${PI_ADDR:-10.20.0.1}"
PI_SSH="${PI_SSH:-ansible@${PI_ADDR}}"
# The key inventory/hosts.yml names. Spelled out rather than left to ssh's
# defaults, because the ansible account only accepts this one.
PI_KEY="${PI_KEY:-${HOME}/.ssh/id_rsa_ansible}"

fails=0

note() { printf '  %s\n' "$*"; }
good() { printf '  ok   %s\n' "$*"; }
bad() { printf '  FAIL %s\n' "$*"; fails=$((fails + 1)); }
heading() { printf '\n%s\n' "$*"; }

pi() {
    ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
        -o ConnectTimeout=10 -i "$PI_KEY" "$PI_SSH" "$@"
}

if ! pi true 2>/dev/null; then
    echo "Cannot reach $PI_SSH with $PI_KEY" >&2
    exit 1
fi

# -----------------------------------------------------------------------------
# 1. The Cloudflare solver
#
# Read from the cgroup, not from `docker stats`: the fault is refused forks,
# which only pids.events records, and an idle reading says nothing. `docker
# top` rather than `docker exec id`, because the latter reports the image's
# declared user and not the uid the process actually runs as.
# -----------------------------------------------------------------------------
heading "The Cloudflare solver (Byparr)"

solver=$(pi 'set -u
name=byparr
if [ "$(sudo docker inspect -f "{{.State.Running}}" "$name" 2>/dev/null)" != true ]; then
  echo "absent"; exit 0
fi
cg=/sys/fs/cgroup/system.slice/docker-$(sudo docker inspect -f "{{.Id}}" "$name").scope
printf "%s %s %s %s %s\n" \
  "$(sudo docker inspect -f "{{if .State.Health}}{{.State.Health.Status}}{{end}}" "$name")" \
  "$(sudo cat "$cg/pids.current" 2>/dev/null || echo 0)" \
  "$(sudo cat "$cg/pids.max" 2>/dev/null || echo 0)" \
  "$(sudo awk "/^max /{print \$2}" "$cg/pids.events" 2>/dev/null || echo 0)" \
  "$(pgrep -c firefox || echo 0)"' 2>/dev/null)

if [ "${solver:-}" = absent ] || [ -z "${solver:-}" ]; then
    note "byparr is not running - nothing tagged for the solver can be searched"
else
    read -r s_health s_pids s_pidmax s_refused s_firefox <<<"$solver"
    note "health=$s_health pids=$s_pids/$s_pidmax refused-forks=$s_refused firefox=$s_firefox"
    if [ "$s_health" != healthy ]; then
        bad "byparr is '$s_health': every solver-backed indexer fails its checks"
    else
        good "byparr is healthy"
    fi
    if [ "${s_refused:-0}" -gt 0 ]; then
        bad "the pid cgroup has refused $s_refused fork(s): Firefox dies with EAGAIN then SIGSEGV"
    else
        good "no refused forks"
    fi
    # One browser is a few hundred threads; several mean solves are leaking.
    if [ "${s_firefox:-0}" -gt 2 ]; then
        bad "$s_firefox firefox processes alive - leaked browsers fill the cgroup over hours"
    fi
fi

# -----------------------------------------------------------------------------
# 2. Indexer bans, and whether they are escalating
# -----------------------------------------------------------------------------
heading "Indexer backoff"

bans=$(pi 'set -u
key=$(sudo sed -n "s#.*<ApiKey>\(.*\)</ApiKey>.*#\1#p" /opt/frey/appdata/prowlarr/config.xml)
[ -n "$key" ] || exit 1
sudo docker exec -e K="$key" prowlarr sh -c \
  "curl -fsS --max-time 20 -H \"X-Api-Key: \$K\" http://127.0.0.1:9696/api/v1/indexer -o /tmp/ix.json \
   && curl -fsS --max-time 20 -H \"X-Api-Key: \$K\" http://127.0.0.1:9696/api/v1/indexerstatus -o /tmp/st.json \
   && python3 - <<PY
import json
names = {i[\"id\"]: i[\"name\"] for i in json.load(open(\"/tmp/ix.json\"))}
for s in json.load(open(\"/tmp/st.json\")):
    print(names.get(s[\"indexerId\"], s[\"indexerId\"]), s.get(\"disabledTill\"), s.get(\"mostRecentFailure\"))
PY"' 2>/dev/null)

if [ -z "${bans:-}" ]; then
    good "no indexer is in backoff"
else
    while read -r b_name b_till b_last; do
        [ -n "$b_name" ] || continue
        note "$b_name banned until $b_till (last failure $b_last)"
    done <<<"$bans"
    note "a ban alone is normal here; what matters is whether the deadline MOVES"
    note "compare across two runs, or read frey_indexer_ban_escalations_total"
fi

escalations=$(pi 'grep -h "^frey_indexer_ban_escalations_total " \
  /opt/frey/metrics/textfile/media_audiobook_pipeline.prom 2>/dev/null | awk "{print \$2}"' 2>/dev/null)
if [ -n "${escalations:-}" ]; then
    note "ban deadlines pushed further out since the collector started: $escalations"
fi

# -----------------------------------------------------------------------------
# 3. The shared media tree
# -----------------------------------------------------------------------------
heading "Shared media tree permissions"

unwritable=$(pi 'find /opt/frey/data/media -type d ! -perm -g=w 2>/dev/null | wc -l' 2>/dev/null)
if [ "${unwritable:-0}" -eq 0 ]; then
    good "every media directory is writable by the media group"
else
    bad "$unwritable directory(ies) are not group-writable: imports into them fail with EACCES"
    pi 'find /opt/frey/data/media -type d ! -perm -g=w -printf "%u:%g %m %p\n" 2>/dev/null | head -5' \
        2>/dev/null | while read -r line; do note "$line"; done
    note "repaired by a --tags media_acquisition deploy"
fi

# -----------------------------------------------------------------------------
# 4. The import helper
# -----------------------------------------------------------------------------
heading "frey-audiobook-import"

import_state=$(pi 'systemctl is-failed frey-audiobook-import.service 2>/dev/null || true')
if [ "${import_state:-}" = failed ]; then
    bad "the unit is in a failed state"
    pi 'sudo journalctl -u frey-audiobook-import.service -n 3 --no-pager 2>/dev/null' \
        2>/dev/null | while read -r line; do note "$line"; done
else
    good "not failed (state: ${import_state:-unknown})"
    note "a transient proxy 404 is tolerated by design - Traefik drops"
    note "qBittorrent's router whenever Gluetun's healthcheck wobbles"
fi

# -----------------------------------------------------------------------------
# 5. ReadMeABook: the pool, and errors WITH THEIR AGE
# -----------------------------------------------------------------------------
heading "ReadMeABook"

if ! pi 'test "$(sudo docker inspect -f "{{.State.Running}}" readmeabook 2>/dev/null)" = true' 2>/dev/null; then
    note "readmeabook is not running - skipped"
else
    # The SQL goes in on stdin and psql reads it with `-f -`. As `-c '...'` it
    # cannot survive ssh -> sh -c -> psql: the quoted literal closes the shell
    # string, and the failure surfaces as the caller's error, never as a
    # quoting error.
    pool=$(printf '%s\n' \
        "SELECT count(*) FILTER (WHERE true), count(*) FILTER (WHERE state='idle') FROM pg_stat_activity;" \
        | pi 'cat > /tmp/ab-pool.sql && sudo docker exec -i readmeabook \
               psql -U postgres -d readmeabook -At -F" " -f - < /tmp/ab-pool.sql 2>/dev/null' \
        2>/dev/null | tr -d '\r')
    if [ -n "${pool:-}" ]; then
        read -r p_total p_idle <<<"$pool"
        note "database connections: $p_total total, $p_idle idle (pool limit 20)"
        # 16 of 20. Leaked connections sit idle for hours still holding a
        # finished statement; at 20 every request fails with a Prisma timeout.
        if [ "${p_idle:-0}" -ge 16 ]; then
            bad "the Prisma pool is nearly exhausted - 'docker restart readmeabook' clears it"
            note "the limit cannot be raised: the image overwrites any DATABASE_URL"
            note "pointing at 127.0.0.1, and skips its own Postgres for any other host"
        else
            good "the pool has headroom"
        fi
    fi

    heading "ReadMeABook request errors, newest occurrence first"
    printf '%s\n' \
        "SELECT count(*), to_char(max(updated_at),'MM-DD HH24:MI'), CASE
            WHEN error_message LIKE '%prisma%' THEN 'prisma pool'
            WHEN error_message LIKE '%EACCES%' THEN 'EACCES (permissions)'
            WHEN error_message LIKE '%ECONNREFUSED%' THEN 'ECONNREFUSED'
            WHEN error_message LIKE '%indexer searches failed%' THEN 'indexer search failed'
            WHEN error_message LIKE '%404%' THEN 'grab 404'
            ELSE left(error_message, 38) END
         FROM requests WHERE coalesce(error_message,'') <> '' AND deleted_at IS NULL
         GROUP BY 3 ORDER BY 2 DESC;" \
        | pi 'cat > /tmp/ab-err.sql && sudo docker exec -i readmeabook \
               psql -U postgres -d readmeabook -At -F"|" -f - < /tmp/ab-err.sql 2>/dev/null' \
        2>/dev/null | tr -d '\r' | while IFS='|' read -r e_n e_when e_class; do
            [ -n "${e_class:-}" ] || continue
            printf '  %-26s %4s request(s), newest %s\n' "$e_class" "$e_n" "$e_when"
        done
    note "an error more than a day old is almost certainly stale text on a"
    note "request nobody retried - not a fault happening now"
fi

# -----------------------------------------------------------------------------
# 6. Chaptarr: can it search at all?
# -----------------------------------------------------------------------------
heading "Chaptarr"

if ! pi 'test "$(sudo docker inspect -f "{{.State.Running}}" chaptarr 2>/dev/null)" = true' 2>/dev/null; then
    note "chaptarr is not running - skipped"
else
    # wget, not curl, and not for taste: Chaptarr's image ships no curl - the
    # same fact that forces `healthcheck_enabled: false` on it - so a
    # curl-only form exits 127 here and reads as "the API is unreachable".
    # It has GNU wget. Chaptarr also has no python3, so the JSON is parsed on
    # this side rather than in the container.
    chap=$(pi 'set -u
key=$(sudo sed -n "s#.*<ApiKey>\(.*\)</ApiKey>.*#\1#p" /opt/frey/appdata/chaptarr/config.xml)
[ -n "$key" ] || exit 1
get() {
  sudo docker exec -e K="$key" -e U="$1" -e O="$2" chaptarr sh -c \
    "if command -v curl >/dev/null 2>&1; then
       curl -fsS --max-time 20 -H \"X-Api-Key: \$K\" -o \"\$O\" \"\$U\"
     else
       wget -q --tries=1 --timeout=20 --header=\"X-Api-Key: \$K\" -O \"\$O\" \"\$U\"
     fi"
}
get "http://127.0.0.1:8789/api/v1/author" /tmp/a.json || exit 1
get "http://127.0.0.1:8789/api/v1/wanted/missing?pageSize=1&monitored=true" /tmp/w.json || exit 1
sudo docker exec chaptarr sh -c "cat /tmp/a.json" > /tmp/chk-a.json
sudo docker exec chaptarr sh -c "cat /tmp/w.json" > /tmp/chk-w.json
python3 - <<PY
import json
a = json.load(open("/tmp/chk-a.json"))
w = json.load(open("/tmp/chk-w.json"))
print(len(a), len([x for x in a if not x.get("monitored")]), w.get("totalRecords"))
PY' 2>/dev/null)
    if [ -z "${chap:-}" ]; then
        note "could not read Chaptarr's API"
    else
        read -r c_total c_unmon c_wanted <<<"$chap"
        note "authors: $c_total, unmonitored: $c_unmon, wanted and missing: $c_wanted"
        if [ "${c_unmon:-0}" -gt 0 ] && [ "${c_wanted:-0}" -eq 0 ]; then
            bad "$c_unmon author(s) unmonitored and nothing wanted: requests cannot be searched"
            note "Chaptarr joins its missing query against the author's monitored"
            note "flag, so an unmonitored author contributes nothing however many"
            note "of its books are monitored. Fix it in Chaptarr's web UI - the"
            note "API accepts the change, answers 202 and discards it (v0.9.965)."
        else
            good "monitoring looks coherent"
        fi
    fi
fi

heading "Result"
if [ "$fails" -eq 0 ]
then
    echo "  all checks passed"
else
    echo "  $fails check(s) failed"
fi
exit $(( fails > 0 ? 1 : 0 ))
