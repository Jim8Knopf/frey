#!/usr/bin/env bash
# =============================================================================
# media-check-updates.sh - compare pinned media image versions against upstream
# =============================================================================
#
# Reads every pinned tag in inventory/group_vars/all/images.yml and reports what
# has moved upstream, so updating is "read this list, edit that one file"
# instead of hunting through roles and registries.
#
# The media stack is most of the list and gives the script its name, but the
# core, identity and monitoring pins are checked too - an image nobody checks is
# an image that silently rots, and those three groups hold the proxy, the login
# page and the alerting that tells you anything is wrong at all.
#
# Nothing is changed. The output is advice.
#
#   ./scripts/media-check-updates.sh
#
# Then edit inventory/group_vars/all/images.yml and apply:
#
#   ansible-playbook -i inventory/hosts.yml playbooks/site.yml \
#     --tags media --vault-password-file .vault_pass
#
# Needs internet, obviously. Run it before you leave a place that has some.
#
# Most upstreams here are GitHub releases, and anonymous GitHub allows 60 API
# calls an hour per address - enough for roughly two runs. Export GITHUB_TOKEN
# (or GH_TOKEN) with no scopes at all to get 5000 instead; the script picks it
# up automatically. Without one, a second run in the same hour reports most
# images as rate-limited rather than as up to date, which is why that case is
# named in the output instead of being folded into "could not check".
#
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VARS_FILE="${REPO_ROOT}/inventory/group_vars/all/images.yml"

if [ ! -r "${VARS_FILE}" ]; then
  echo "cannot read ${VARS_FILE}" >&2
  exit 1
fi

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }

python3 - "$VARS_FILE" <<'PYTHON'
import json
import sys
import urllib.error
import urllib.request

try:
    import yaml
except ImportError:
    sys.exit("python3 yaml module is required (pip install pyyaml)")

doc = yaml.safe_load(open(sys.argv[1])) or {}

# group label -> {name: pinned tag}. The flat top-level pins are collected into
# a group of their own so every pin in the file lands in exactly one section.
GROUPS = [
    ("core", {
        "traefik": doc.get("traefik_version"),
        "dashy": doc.get("dashy_version"),
        "immich": doc.get("immich_version"),
        "silverbullet": doc.get("silverbullet_version"),
        "local_ai_llama": doc.get("local_ai_llama_version"),
        "local_ai_hermes": doc.get("local_ai_hermes_version"),
        "local_ai_openwebui": doc.get("local_ai_openwebui_version"),
    }),
    ("identity", doc.get("identity_versions") or {}),
    ("media", doc.get("media_versions") or {}),
    ("monitoring", doc.get("monitoring_versions") or {}),
]
GROUPS = [(label, {k: v for k, v in pins.items() if v}) for label, pins in GROUPS]
if not any(pins for _, pins in GROUPS):
    sys.exit("no pinned versions found in " + sys.argv[1])


import os

# A token is optional and needs no scopes - it only raises the rate limit.
GH_HEADERS = {"User-Agent": "frey-image-check"}
_gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
if _gh_token:
    GH_HEADERS["Authorization"] = "Bearer " + _gh_token

# Set once a GitHub call comes back rate-limited, so the summary can say so
# rather than letting every remaining row read as a network failure.
rate_limited = False


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


# linuxserver.io publishes the authoritative current version for its images.
def lsio_latest():
    try:
        data = get_json("https://api.linuxserver.io/api/v1/images?include_config=false")
        return {
            img["name"]: img.get("version")
            for img in data["data"]["repositories"]["linuxserver"]
        }
    except Exception:
        return {}


def gh_latest(repo):
    global rate_limited
    try:
        return get_json(
            f"https://api.github.com/repos/{repo}/releases/latest", GH_HEADERS
        ).get("tag_name")
    except urllib.error.HTTPError as exc:
        # GitHub answers an exhausted limit with 403 (or 429), not with a 4xx
        # that mentions the repository. Remember it; the row still reads "?".
        if exc.code in (403, 429):
            rate_limited = True
        return None
    except Exception:
        return None


def hub_latest_date(repo, suffix):
    """Newest YYYY-MM-DD<suffix> tag on Docker Hub.

    LLDAP is pinned to a dated build rather than to a release tag, so comparing
    it against the latest GitHub release reports a permanent, meaningless
    difference. The dated tags are the channel; the newest one is the answer.
    """
    try:
        data = get_json(
            f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100&ordering=last_updated"
        )
    except Exception:
        return None
    import re

    dates = [
        t["name"]
        for t in data.get("results", [])
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}" + re.escape(suffix), t["name"])
    ]
    return max(dates) if dates else None


def hub_latest(repo):
    """Newest semver-looking tag on Docker Hub."""
    try:
        data = get_json(
            f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100&ordering=last_updated"
        )
    except Exception:
        return None
    import re

    best = None
    for tag in data.get("results", []):
        name = tag["name"]
        if not re.fullmatch(r"v?\d+(\.\d+)*", name):
            continue
        key = [int(p) for p in name.lstrip("v").split(".")]
        if best is None or key > best[0]:
            best = (key, name)
    return best[1] if best else None


def strip_ls(version):
    """Drop linuxserver's own -lsNNN build suffix."""
    import re

    return re.sub(r"-ls\d+$", "", version or "")


def norm(version):
    return (version or "").removeprefix("version-").lstrip("v")


def same_version(pinned, latest):
    """Is `pinned` already tracking `latest`?

    A deliberately short pin is not out of date. Tags like "1" or "v3" track
    a major line and move on their own, so "1" against upstream 1.10.8 is
    correct, not stale - only a longer, differing version is a real update.
    """
    # Strip the -lsNNN build suffix from BOTH sides: a pin may carry it too
    # (jellyfin is pinned as "12.3ubu2604-ls56"), and comparing a stripped
    # upstream against an unstripped pin never matches.
    p, l = norm(strip_ls(pinned)), norm(strip_ls(latest))
    if not p or not l:
        return False
    if p == l:
        return True
    # pinned is a shorter prefix on a version-component boundary -> tracking
    return l.startswith(p + ".")


# pin name -> how to find its current upstream version. Names are unique across
# the groups, so one table per source covers the whole file.
LSIO = {"jellyfin", "prowlarr", "jackett", "sonarr", "radarr", "lidarr", "bazarr", "qbittorrent"}
GITHUB = {
    "traefik": "traefik/traefik",
    "dashy": "Lissy93/dashy",
    "immich": "immich-app/immich",
    "silverbullet": "silverbulletmd/silverbullet",
    "local_ai_openwebui": "open-webui/open-webui",
    "authelia": "authelia/authelia",
    "dockge": "louislam/dockge",
    "prometheus": "prometheus/prometheus",
    "alertmanager": "prometheus/alertmanager",
    "node_exporter": "prometheus/node_exporter",
    "blackbox_exporter": "prometheus/blackbox_exporter",
    "grafana": "grafana/grafana",
    "loki": "grafana/loki",
    "alloy": "grafana/alloy",
    "navidrome": "navidrome/navidrome",
    "audiobookshelf": "advplyr/audiobookshelf",
    "readmeabook": "kikootwo/ReadMeABook",
    "seerr": "seerr-team/seerr",
    "maintainerr": "jorenn92/Maintainerr",
    "jellystat": "CyferShepard/Jellystat",
    "recyclarr": "recyclarr/recyclarr",
    "cleanuparr": "Cleanuparr/Cleanuparr",
    "unpackerr": "Unpackerr/unpackerr",
    "byparr": "ThePhaseless/Byparr",
    "gluetun": "qdm12/gluetun",
    "slskd": "slskd/slskd",
    "soularr": "mrusse/soularr",
}
HUB = {
    "chaptarr": "chaptarr/chaptarr",
    "audiobookrequest": "markbeep/audiobookrequest",
    "dnsmasq": "dockurr/dnsmasq",
    "local_ai_hermes": "nousresearch/hermes-agent",
}
# pin name -> (Docker Hub repo, tag suffix) for pins that track a dated build
# instead of a release tag.
HUB_DATED = {
    "lldap": ("lldap/lldap", "-alpine"),
}
# Pins whose upstream number is not the question. Each of these is a decision
# that outlives any single release, so the note is the answer, not the version.
SKIP = {
    "jellystat_db": "PostgreSQL major upgrades need a migration, not a bump - check deliberately",
    "relay_base": "stays on the python 3.14/alpine3.24 line; take patch releases only",
    "cadvisor": "gcr.io publishes nothing past v0.55.1, whatever GitHub tags",
    "readmeabook": "locally rebuilt against hashed Next.js chunk names - see images.yml",
    "recyclarr": "v9 turned the image into a server; moving is a role change",
    "local_ai_llama": "tag must be verified against the served model - see images.yml",
}

lsio = lsio_latest()
sections, notes = [], []

for label, versions in GROUPS:
    rows = []
    for name in sorted(versions):
        pinned = str(versions[name])
        if name in SKIP:
            notes.append(f"{name}: pinned {pinned} - {SKIP[name]}")
            continue
        if name in LSIO:
            latest = lsio.get(name)
            # linuxserver reports "<upstream>-lsNNN", where -lsNNN is their own
            # build number. Compare only the upstream part, or every image looks
            # permanently out of date.
            current = latest
            same = latest is not None and same_version(pinned, strip_ls(latest))
        elif name in GITHUB:
            latest = gh_latest(GITHUB[name])
            current = latest
            same = latest is not None and same_version(pinned, latest)
        elif name in HUB:
            latest = hub_latest(HUB[name])
            current = latest
            same = latest is not None and same_version(pinned, latest)
        elif name in HUB_DATED:
            latest = hub_latest_date(*HUB_DATED[name])
            current = latest
            same = latest is not None and pinned == latest
        else:
            notes.append(f"{name}: no upstream source configured in this script")
            continue
        rows.append((name, pinned, current, same))
    if rows:
        sections.append((label, rows))

all_rows = [r for _, rows in sections for r in rows]
width = max((len(r[0]) for r in all_rows), default=10)
outdated = 0
unknown = 0
for label, rows in sections:
    print()
    print(f"--- {label} ".ljust(width + 56, "-"))
    print(f"{'service'.ljust(width)}  {'pinned'.ljust(26)}  upstream")
    for name, pinned, latest, same in rows:
        if latest is None:
            mark, shown = "  ?", "could not check"
            unknown += 1
        elif same:
            mark, shown = "   ", "up to date"
        else:
            mark, shown = " ->", str(latest)
            outdated += 1
        print(f"{name.ljust(width)}  {pinned.ljust(26)} {mark} {shown}")

print()
if outdated:
    print(f"{outdated} image(s) have a newer upstream version.")
    print("For a linuxserver image, the tag is 'version-' + the upstream version shown.")
    print("Upstream here is the project's latest RELEASE; a few projects tag")
    print("releases differently from their published images, so check the tag")
    print("exists before applying:  docker manifest inspect <image>:<tag>")
    print()
    print("Edit:  inventory/group_vars/all/images.yml")
    print("Apply: ansible-playbook playbooks/site.yml --tags <module>")
    print("       (media, proxy, identity and monitoring are separate tags -")
    print("        deploy the group you changed, not the whole host)")
elif not unknown:
    print("All checked images are on their latest known versions.")
else:
    print("No updates found among checked images; some checks failed.")
if unknown:
    print(f"{unknown} image(s) could not be checked.")
if rate_limited:
    print(
        "At least one of those was GitHub's rate limit, not a network fault:\n"
        "  anonymous calls are capped at 60/hour. Wait an hour, or export\n"
        "  GITHUB_TOKEN (no scopes needed) and run again."
    )
for note in notes:
    print("note: " + note)
print()
PYTHON
